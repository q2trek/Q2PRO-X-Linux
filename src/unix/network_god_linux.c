/*
Copyright (C) 2026 Q2PRO-X

This program is free software; you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation; either version 2 of the License, or
(at your option) any later version.
*/

#include "../client/client.h"
#include "../client/network_god_internal.h"

#include <arpa/inet.h>
#include <limits.h>
#include <linux/rtnetlink.h>
#include <net/if.h>
#include <net/if_arp.h>
#include <netinet/ip_icmp.h>
#include <unistd.h>

static int ng_sample_socket(int domain, int protocol)
{
    const struct timeval timeout = { .tv_usec = 200000 };
    int fd = socket(domain, SOCK_DGRAM | SOCK_CLOEXEC, protocol);

    if (fd < 0)
        return -1;
    if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) ||
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout))) {
        close(fd);
        return -1;
    }
    return fd;
}

static bool ng_rtnl_query(int fd, const struct nlmsghdr *request,
                          struct nlmsghdr *reply, size_t capacity,
                          unsigned type, size_t payload)
{
    struct sockaddr_nl kernel = { .nl_family = AF_NETLINK };
    socklen_t address_len = sizeof(kernel);

    if (sendto(fd, request, request->nlmsg_len, 0,
               (struct sockaddr *)&kernel, sizeof(kernel)) != request->nlmsg_len)
        return false;
    ssize_t size = recvfrom(fd, reply, capacity, MSG_TRUNC,
                            (struct sockaddr *)&kernel, &address_len);
    return size >= (ssize_t)sizeof(*reply) && (size_t)size <= capacity &&
           address_len == sizeof(kernel) && kernel.nl_family == AF_NETLINK &&
           kernel.nl_pid == 0 && NLMSG_OK(reply, size) &&
           reply->nlmsg_seq == request->nlmsg_seq && reply->nlmsg_type == type &&
           reply->nlmsg_len >= NLMSG_LENGTH(payload);
}

static void ng_route_attr(void *request, unsigned type,
                          const void *value, size_t size)
{
    struct nlmsghdr *header = request;
    struct rtattr *attr = (void *)((char *)request + header->nlmsg_len);

    attr->rta_type = type;
    attr->rta_len = RTA_LENGTH(size);
    memcpy(RTA_DATA(attr), value, size);
    header->nlmsg_len += RTA_SPACE(size);
}

static struct in_addr ng_get_route(int fd, const netadr_t *remote, const netadr_t *local,
                                   ng_linux_hostnet_sample_t *sample)
{
    unsigned family = remote->type == NA_IP6 ? AF_INET6 : AF_INET;
    unsigned address_size = family == AF_INET6 ? 16 : 4;
    struct {
        struct nlmsghdr header;
        struct rtmsg route;
        uint8_t attrs[2 * RTA_SPACE(16) + RTA_SPACE(4) +
                      RTA_SPACE(1) + 2 * RTA_SPACE(2)];
    } req = {
        .header = { .nlmsg_len = NLMSG_LENGTH(sizeof(struct rtmsg)),
                    .nlmsg_type = RTM_GETROUTE, .nlmsg_flags = NLM_F_REQUEST,
                    .nlmsg_seq = 1 },
        .route = { .rtm_family = family, .rtm_dst_len = 8 * address_size },
    };
    const netadrip_t any = { 0 };
    const uint8_t protocol = IPPROTO_UDP;
    struct in_addr gateway = { 0 };
    _Alignas(struct nlmsghdr) unsigned char storage[8192];
    struct nlmsghdr *reply = (void *)storage;

    if (remote->type == NA_LOOPBACK) {
        const uint32_t loopback = htonl(INADDR_LOOPBACK);
        ng_route_attr(&req, RTA_DST, &loopback, sizeof(loopback));
    } else {
        ng_route_attr(&req, RTA_DST, remote->ip.u8, address_size);
        ng_route_attr(&req, RTA_IP_PROTO, &protocol, sizeof(protocol));
        ng_route_attr(&req, RTA_DPORT, &remote->port, sizeof(remote->port));
        if (local->type == remote->type) {
            if (memcmp(&local->ip, &any, address_size)) {
                req.route.rtm_src_len = 8 * address_size;
                ng_route_attr(&req, RTA_SRC, local->ip.u8, address_size);
            }
            if (local->port)
                ng_route_attr(&req, RTA_SPORT, &local->port, sizeof(local->port));
        }
        if (family == AF_INET6 && remote->scope_id)
            ng_route_attr(&req, RTA_OIF, &remote->scope_id, sizeof(remote->scope_id));
    }
    if (!ng_rtnl_query(fd, &req.header, reply, sizeof(storage),
                       RTM_NEWROUTE, sizeof(struct rtmsg)))
        return gateway;
    const struct rtmsg *route = NLMSG_DATA(reply);
    if (route->rtm_family != family ||
        (route->rtm_type != RTN_UNICAST && route->rtm_type != RTN_LOCAL))
        return gateway;

    uint32_t ifindex = 0;
    int remaining = RTM_PAYLOAD(reply);
    for (const struct rtattr *a = RTM_RTA(route); RTA_OK(a, remaining);
         a = RTA_NEXT(a, remaining)) {
        if (a->rta_type == RTA_OIF) {
            if (RTA_PAYLOAD(a) != sizeof(ifindex))
                return (struct in_addr){ 0 };
            memcpy(&ifindex, RTA_DATA(a), sizeof(ifindex));
        }
        if (a->rta_type == RTA_GATEWAY) {
            if (RTA_PAYLOAD(a) != address_size)
                return (struct in_addr){ 0 };
            if (family == AF_INET)
                memcpy(&gateway, RTA_DATA(a), sizeof(gateway));
        }
    }
    /* RTA_NEXT may consume omitted padding at the end of the last attribute. */
    if (remaining > 0)
        return (struct in_addr){ 0 };
    sample->ifindex = ifindex;
    return gateway;
}

static bool ng_attr_string(char *dst, size_t capacity, const struct rtattr *a)
{
    size_t size = RTA_PAYLOAD(a);
    const char *value = RTA_DATA(a);

    if (!size || size > capacity || value[size - 1] != '\0')
        return false;
    memcpy(dst, value, size);
    return true;
}

static void ng_read_link_sysfs(ng_linux_hostnet_sample_t *sample)
{
    char path[128], target[256];
    const char *interface = sample->route.interface;

    if (strchr(interface, '/') || !strcmp(interface, ".") || !strcmp(interface, ".."))
        return;

    snprintf(path, sizeof(path), "/sys/class/net/%s", interface);
    ssize_t size = readlink(path, target, sizeof(target) - 1);
    if (size > 0) {
        target[size] = '\0';
        sample->virtual_link = strstr(target, "/devices/virtual/net/") != NULL;
        sample->route.have_virtual = true;
    }

    snprintf(path, sizeof(path), "/sys/class/net/%s/phy80211", interface);
    sample->wireless = access(path, F_OK) == 0;
    sample->route.have_wireless = sample->wireless;
    snprintf(path, sizeof(path), "/sys/class/net/%s/speed", interface);
    FILE *speed = fopen(path, "re");
    if (speed) {
        long mbps;
        if (fscanf(speed, "%ld", &mbps) == 1 && mbps >= 0 && mbps <= INT_MAX)
            sample->link_mbps = (int)mbps;
        fclose(speed);
    }
}

static void ng_get_link(int fd, bool monitor, ng_linux_hostnet_sample_t *sample,
                        void (*counters_read)(uint64_t))
{
    struct {
        struct nlmsghdr header;
        struct ifinfomsg link;
    } req = {
        .header = { .nlmsg_len = NLMSG_LENGTH(sizeof(struct ifinfomsg)),
                    .nlmsg_type = RTM_GETLINK, .nlmsg_flags = NLM_F_REQUEST,
                    .nlmsg_seq = 2 },
        .link = { .ifi_index = sample->ifindex },
    };
    _Alignas(struct nlmsghdr) unsigned char storage[32768];
    struct nlmsghdr *reply = (void *)storage;

    if (!ng_rtnl_query(fd, &req.header, reply, sizeof(storage),
                       RTM_NEWLINK, sizeof(struct ifinfomsg)))
        return;
    const struct ifinfomsg *link = NLMSG_DATA(reply);
    if (link->ifi_index != req.link.ifi_index)
        return;

    ng_linux_hostnet_sample_t parsed = *sample;
    int remaining = IFLA_PAYLOAD(reply);
    for (const struct rtattr *a = IFLA_RTA(link); RTA_OK(a, remaining);
         a = RTA_NEXT(a, remaining)) {
        if (a->rta_type == IFLA_IFNAME)
            ng_attr_string(parsed.route.interface, sizeof(parsed.route.interface), a);
        if (a->rta_type == IFLA_LINKINFO) {
            int nested = RTA_PAYLOAD(a);
            for (const struct rtattr *info = RTA_DATA(a); RTA_OK(info, nested);
                 info = RTA_NEXT(info, nested)) {
                if (info->rta_type == IFLA_INFO_KIND)
                    ng_attr_string(parsed.route.kind, sizeof(parsed.route.kind), info);
            }
            if (nested > 0)
                parsed.route.kind[0] = '\0';
        }
        if (monitor && a->rta_type == IFLA_STATS64 &&
            RTA_PAYLOAD(a) >= offsetof(struct rtnl_link_stats64, rx_errors)) {
            struct rtnl_link_stats64 stats;
            parsed.counters_us = Sys_Microseconds();
            memcpy(&stats, RTA_DATA(a), offsetof(struct rtnl_link_stats64, rx_errors));
            parsed.rx_bytes = stats.rx_bytes;
            parsed.tx_bytes = stats.tx_bytes;
            parsed.have_counters = true;
        }
    }
    if (remaining > 0)
        return;
    *sample = parsed;
    if (sample->have_counters)
        counters_read(sample->counters_us);

    sample->have_link = true;
    sample->link_up = (link->ifi_flags & (IFF_UP | IFF_RUNNING)) ==
                      (IFF_UP | IFF_RUNNING);
    if (sample->route.interface[0])
        ng_read_link_sysfs(sample);
    if (link->ifi_type == ARPHRD_LOOPBACK || !strcmp(sample->route.kind, "veth")) {
        sample->virtual_link = true;
        sample->route.have_virtual = true;
    }
    if (!sample->route.kind[0]) {
        if (sample->wireless)
            strcpy(sample->route.kind, "Wi-Fi");
        else if (link->ifi_type == ARPHRD_LOOPBACK)
            strcpy(sample->route.kind, "loopback");
    }
    sample->loopback = link->ifi_type == ARPHRD_LOOPBACK;
    if (link->ifi_type == ARPHRD_ETHER)
        sample->ethernet_header_bytes = 14;
}

static void ng_ping_gateway(struct in_addr gateway, ng_linux_hostnet_sample_t *sample)
{
    const struct sockaddr_in address = { .sin_family = AF_INET, .sin_addr = gateway };
    int ms[3];
    int fd = ng_sample_socket(AF_INET, IPPROTO_ICMP);

    if (fd < 0)
        return;
    if (setsockopt(fd, SOL_SOCKET, SO_BINDTOIFINDEX, &sample->ifindex, sizeof(sample->ifindex)) ||
        connect(fd, (const struct sockaddr *)&address, sizeof(address))) {
        close(fd);
        return;
    }

    const unsigned packet_bytes = 20 + sizeof(struct icmphdr) +
                                  sample->ethernet_header_bytes;
    for (unsigned i = 0; i < q_countof(ms); ++i) {
        const struct icmphdr ping = { .type = ICMP_ECHO, .un.echo.sequence = htons(i) };
        struct icmphdr pong;
        uint64_t start = Sys_Microseconds();

        if (send(fd, &ping, sizeof(ping), 0) != sizeof(ping))
            continue;
        sample->probe_tx_bytes += packet_bytes;
        if (recv(fd, &pong, sizeof(pong), MSG_TRUNC) == sizeof(pong) &&
            pong.type == ICMP_ECHOREPLY && pong.code == 0) {
            sample->probe_rx_bytes += packet_bytes;
            if (pong.un.echo.sequence == ping.un.echo.sequence)
                ms[sample->gateway_samples++] = (Sys_Microseconds() - start + 500) / 1000;
        }
    }
    close(fd);
    if (sample->gateway_samples == q_countof(ms))
        sample->gateway_rtt_ms = ng_median_int(ms, q_countof(ms));
}

void NG_LinuxHostNet_Collect(const netadr_t *remote, const netadr_t *local, bool monitor,
                            ng_linux_hostnet_sample_t *sample,
                            void (*counters_read)(uint64_t))
{
    sample->link_mbps = NG_NO_VALUE;
    sample->gateway_rtt_ms = NG_NO_VALUE;
    if (!local || (remote->type != NA_IP && remote->type != NA_IP6 &&
                   remote->type != NA_LOOPBACK))
        return;

    int fd = ng_sample_socket(AF_NETLINK, NETLINK_ROUTE);
    if (fd < 0)
        return;
    struct in_addr gateway = ng_get_route(fd, remote, local, sample);
    if (sample->ifindex)
        ng_get_link(fd, monitor, sample, counters_read);
    close(fd);
    if (sample->ifindex && gateway.s_addr) {
        inet_ntop(AF_INET, &gateway, sample->route.gateway, sizeof(sample->route.gateway));
        ng_ping_gateway(gateway, sample);
    }
}
