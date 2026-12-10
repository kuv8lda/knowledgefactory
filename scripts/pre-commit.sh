#!/bin/sh
# Refresh the local generated index without changing the Git staging area.
_RTT=$(command -v rtt 2>/dev/null)
if [ -n "$_RTT" ]; then
    "$_RTT" update . 2>/dev/null
fi
exit 0
