#ifndef CLIENT_CURL_PROTOCOLS_H
#define CLIENT_CURL_PROTOCOLS_H

#include <stdbool.h>

#include <curl/curl.h>

#ifndef CURL_IGNORE_DEPRECATION
#define CURL_IGNORE_DEPRECATION(statements) statements
#endif

static inline CURLcode CL_CurlSetHttpProtocols(CURL *curl, bool allow_http)
{
#if CURL_AT_LEAST_VERSION(7, 85, 0)
    const char *protocols = allow_http ? "http,https" : "https";
    CURLcode rc = curl_easy_setopt(curl, CURLOPT_PROTOCOLS_STR, protocols);
    if (rc == CURLE_OK)
        rc = curl_easy_setopt(curl, CURLOPT_REDIR_PROTOCOLS_STR, protocols);
    if (rc != CURLE_UNKNOWN_OPTION)
        return rc;
#endif

    const long mask = CURLPROTO_HTTPS | (allow_http ? CURLPROTO_HTTP : 0L);
    CURL_IGNORE_DEPRECATION(
        CURLcode result = curl_easy_setopt(curl, CURLOPT_PROTOCOLS, mask);
        if (result == CURLE_OK)
            result = curl_easy_setopt(curl, CURLOPT_REDIR_PROTOCOLS, mask);
    )
    return result;
}

#endif
