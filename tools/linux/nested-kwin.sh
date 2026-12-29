#!/bin/sh
exec /usr/bin/python3 -IB "${0%/*}/nested-kwin.py" "$@"
