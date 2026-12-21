#!/bin/sh
# certbot deploy hook: lets nginx worker processes (group ssl-cert) read the
# certificates of customer and console host names (*.hr.staunchtec.com).
# nginx loads those per request (ssl_certificate with $ssl_server_name), in
# the workers, which do not run as root. Other certificates are not touched.
#
# Install once:
#   sudo install -m 755 docs/saas/hrms-cert-perms.sh /etc/letsencrypt/renewal-hooks/deploy/hrms-cert-perms.sh
#   sudo usermod -aG ssl-cert www-data
# New customer:
#   sudo certbot certonly --webroot -w /var/www/hrms-test -d acme.hr.staunchtec.com \
#       --cert-name acme.hr.staunchtec.com --deploy-hook /etc/letsencrypt/renewal-hooks/deploy/hrms-cert-perms.sh
# Existing certificate: RENEWED_LINEAGE=/etc/letsencrypt/live/<host> sudo -E <this script>
set -e
SUFFIX=".hr.staunchtec.com"
GROUP="ssl-cert"

name=$(basename "${RENEWED_LINEAGE:-}")
case "$name" in
    *"$SUFFIX") ;;
    *) exit 0 ;;
esac

getent group "$GROUP" >/dev/null || groupadd --system "$GROUP"
for dir in /etc/letsencrypt/live /etc/letsencrypt/archive \
           "/etc/letsencrypt/live/$name" "/etc/letsencrypt/archive/$name"; do
    chgrp "$GROUP" "$dir"
    chmod 750 "$dir"
done
chgrp "$GROUP" /etc/letsencrypt/archive/"$name"/*.pem
chmod 640 /etc/letsencrypt/archive/"$name"/privkey*.pem
