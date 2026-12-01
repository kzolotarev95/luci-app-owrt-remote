#!/bin/sh
# Reserved file in the signed v125 update inventory. No migration runs in v126.
case "${1:-}" in
    working-profile) exit 0 ;;
    phase) printf 'retired\n' ;;
    *) exit 0 ;;
esac
