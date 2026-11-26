
#!/bin/sh
set -eu

: "${ICECAST_SOURCE_PASSWORD:=hackme}"
: "${ICECAST_ADMIN_PASSWORD:=admin}"

# Encode the XML text, then quote it for the sed replacement below.
password_replacement() {
    printf '%s' "$1" |
        sed -z -e 's/&/\&amp;/g' \
            -e 's/</\&lt;/g' \
            -e 's/>/\&gt;/g' \
            -e 's/"/\&quot;/g' \
            -e "s/'/\&apos;/g" \
            -e 's/\n/\&#10;/g' \
            -e 's/\r/\&#13;/g' \
            -e 's/[\\&|]/\\&/g'
}

SOURCE_PASSWORD=$(password_replacement "$ICECAST_SOURCE_PASSWORD")
ADMIN_PASSWORD=$(password_replacement "$ICECAST_ADMIN_PASSWORD")

sed -i \
    -e "s|<source-password>.*</source-password>|<source-password>${SOURCE_PASSWORD}</source-password>|" \
    -e "s|<admin-password>.*</admin-password>|<admin-password>${ADMIN_PASSWORD}</admin-password>|" \
    /etc/icecast2/icecast.xml

exec icecast2 -c /etc/icecast2/icecast.xml

