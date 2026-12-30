// Build with -std=c++17 -pthread -I<patched client-sdk-cpp>/src.
#include "room_listener.h"
#include <cassert>
#include <future>
#include <stdexcept>
#include <thread>

struct Event {
    uint64_t room;
    int seq;
    bool has_room_event() const { return room != 0; }
    bool has_rpc_method_invocation() const { return false; }
    const Event& room_event() const { return *this; }
    bool has_disconnected() const { return seq == 10; }
    bool has_eos() const { return seq == 11; }
    uint64_t room_handle() const { return room; }
};

int main() {
    using Listener = livekit::RoomListener<Event>;
    std::vector<int> seen;
    Listener failed([&](const Event& e) { seen.push_back(e.seq); });
    auto late = failed;
    failed.handle()->store(3);
    failed({3, 1});
    failed.close(); // failed connect, including a callback snapshot taken before removal
    late({3, 2});
    assert(seen.empty());

    std::promise<void> blocked, finish;
    auto done = finish.get_future();
    Listener queue([&](const Event& e) {
        seen.push_back(e.seq);
        if (e.seq == 1) {
            blocked.set_value();
            done.wait();
        }
    });
    queue({1, -1});
    queue.handle()->store(42);
    queue({2, -2});
    queue({42, 1});
    queue({42, 2});
    assert(seen.empty());
    std::thread connect([&] { queue.publish(); });
    blocked.get_future().wait();
    queue({42, 3});
    finish.set_value();
    connect.join();
    queue({42, 4});
    queue({1, -3});
    assert((seen == std::vector<int>{1, 2, 3, 4}));
    queue.close();
    queue({42, 5});
    assert(seen.size() == 4);

    // A snapshot already inside a live callback pins the owner until return.
    std::promise<void> entered, resume, closing;
    auto may_return = resume.get_future();
    Listener active([&](const Event&) {
        entered.set_value();
        may_return.wait();
    });
    active.handle()->store(12);
    active.publish();
    std::thread delivery([active] { active({12, 1}); });
    entered.get_future().wait();
    auto removal = std::async(std::launch::async, [&] {
        closing.set_value();
        active.close();
    });
    closing.get_future().wait();
    assert(removal.wait_for(std::chrono::milliseconds(30)) == std::future_status::timeout);
    resume.set_value();
    delivery.join();
    removal.get();
    active({12, 2});

    Listener throwing([](const Event&) { throw std::runtime_error("delegate"); });
    throwing.handle()->store(1);
    throwing.publish();
    try { throwing({1, 1}); assert(false); }
    catch (const std::runtime_error&) {}
    throwing.close();

    for (int terminal : {10, 11}) {
        Listener early([](const Event&) {});
        early.handle()->store(1);
        early({1, terminal});
        assert(!early.publish());
        early.close();
    }

    Listener replay([](const Event&) { throw std::runtime_error("subscription"); });
    replay.handle()->store(25);
    replay({25, 1});
    try { replay.publish(); assert(false); }
    catch (const std::runtime_error&) {}
    replay.close();
    replay({25, 2});
}
