#!/bin/sh
# The catalog and its key are provisioned with the trusted router package,
# never fetched together from an untrusted mirror.
verify_xray_package() {
    local archive tag asset digest catalog key signature found
    archive=$1; tag=$2; asset=$3; digest=$4
    catalog=/etc/owrt-remote/xray-trusted-catalog
    signature=/etc/owrt-remote/xray-trusted-catalog.sig
    key=/etc/owrt-remote/xray-update-public-key.pem
    [ -s "$catalog" ] && [ -s "$signature" ] && [ -s "$key" ] || {
        log 'Xray: signed catalog not provisioned; existing binary/cache preserved. Install a verified router package with the trusted catalog.'
        return 1
    }
    command -v openssl >/dev/null 2>&1 || install_package openssl-util || return 1
    openssl pkeyutl -verify -pubin -inkey "$key" -rawin -in "$catalog" -sigfile "$signature" >/dev/null 2>&1 || {
        log 'Xray: trusted catalog signature invalid; existing binary/cache preserved'; return 1;
    }
    found=$(awk -v tag="$tag" -v asset="$asset" '$1==tag && $2==asset { print $3; count++ } END { if(count!=1) exit 1 }' "$catalog") || return 2
    [ "$found" = "$digest" ] && [ "$(xray_digest "$archive")" = "$found" ] || {
        log 'Xray: package is not covered by the trusted signature'; return 1;
    }
}
