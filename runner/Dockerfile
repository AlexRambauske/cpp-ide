# Runner image for the C++ IDE: gcc:14 plus a launcher that disables
# process execution (execve/execveat) for user programs, and a precompiled
# <bits/stdc++.h>. Build offline with:
#   docker build -t cpp-ide-runner:2 /opt/cpp-ide/runner
FROM gcc:14
COPY launch.c /tmp/launch.c
RUN gcc -O2 -Wall -Wextra -Werror -o /usr/local/bin/cpp-ide-launch /tmp/launch.c \
    && rm /tmp/launch.c \
    && chown root:root /usr/local/bin/cpp-ide-launch \
    && chmod 0755 /usr/local/bin/cpp-ide-launch
# Precompiled headers for the exact flags backend/server.py compiles with
# (COMPILE_FLAGS there; keep both in step). When a program's first #include is
# <bits/stdc++.h> or <iostream>, g++ loads the .gch next to that header by itself:
# about 3x faster for <bits/stdc++.h>, 2x for <iostream>. If the flags ever differ,
# g++ silently ignores the PCH and reads the header as before.
RUN F="-std=c++23 -O2 -pipe -fstack-protector-strong -D_FORTIFY_SOURCE=2" \
    && for inc in bits/stdc++.h iostream; do \
         H="$(echo "#include <$inc>" | g++ $F -x c++ -E -H - 2>&1 >/dev/null | grep -m1 "/$inc\$" | awk '{print $2}')" \
         && test -f "$H" \
         && g++ $F -x c++-header "$H" -o "$H.gch" \
         && chmod 0444 "$H.gch" || exit 1; \
       done
