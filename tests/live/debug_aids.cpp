// Target for tests/live/test_live_debug_aids.py. The tests find lines by
// their trailing "// mark: NAME" comments, so lines can be added freely.
#include <csignal>
#include <cstdio>
#include <map>
#include <string>
#include <vector>

struct Point {
    int x;
    int y;
};

int containers() {
    Point p{1, 2};
    std::vector<int> v;
    std::string s = "before";
    int arr[3] = {0, 0, 0};
    int big[300];
    for (int i = 0; i < 300; i++) big[i] = i;
    int n = 0;                 // mark: containers
    p.x = 42;
    v.push_back(7);
    s = "after";
    arr[1] = 9;
    big[299] = -1;
    n = 5;
    return n + p.x + arr[1] + big[0] + (int)v.size() + (int)s.size();
}

int accumulate(int limit) {
    int total = 0;
    for (int i = 0; i < limit; i++) {
        Point p{i, i * i};
        total += p.y;          // mark: loop
    }
    return total;              // mark: loop done
}

int deref(int *where, const Point &origin) {
    int before = origin.x;
    return before + *where;    // mark: crash
}

int middle(int *where) {
    Point origin{3, 4};
    std::vector<int> seen{1, 2, 3};
    return deref(where, origin) + (int)seen.size();
}

int main(int argc, char **argv) {
    std::string mode = argc > 1 ? argv[1] : "";
    if (mode == "containers") return containers();
    if (mode == "spin") {
        for (volatile long i = 0;; i = i + 1) {}
    }
    if (mode == "raise") raise(SIGSEGV);
    int total = accumulate(5);
    printf("total=%d\n", total);
    fflush(stdout);
    if (mode == "crash") return middle(nullptr);
    return 0;
}
