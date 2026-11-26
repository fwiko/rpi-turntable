
#!/bin/sh
set -eu

: "${ICECAST_SOURCE_PASSWORD:=hackme}"
: "${ICECAST_ADMIN_PASSWORD:=admin}"

# Escape XML special characters in passwords.
xml_escape() {
    printf '%s' "$1" |
        sed -e 's/&/\&amp;/g' \
            -e 's/</\&lt;/g' \
            -e 's/>/\&gt;/g' \
            -e 's/"/\&quot;/g' \
            -e "s/'/\&apos;/g"
}

SOURCE_PASSWORD=$(xml_escape "$ICECAST_SOURCE_PASSWORD")
ADMIN_PASSWORD=$(xml_escape "$ICECAST_ADMIN_PASSWORD")

sed -i \
    -e "s|<source-password>.*</source-password>|<source-password>${SOURCE_PASSWORD}</source-password>|" \
    -e "s|<admin-password>.*</admin-password>|<admin-password>${ADMIN_PASSWORD}</admin-password>|" \
    /etc/icecast2/icecast.xml

exec icecast2 -c /etc/icecast2/icecast.xml

