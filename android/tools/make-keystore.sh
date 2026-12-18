#!/bin/sh
# Creates the key that signs your releases and prints the four values for the GitHub secrets.
# Needs a JDK (keytool). Keep lyrix.keystore somewhere safe and never commit it: with the same key, new
# versions install over old ones; with a different key, people have to uninstall first.
set -e
printf "Password for the key (at least 6 characters): "
stty -echo; read -r PASS; stty echo; echo
keytool -genkeypair -keystore lyrix.keystore -alias lyrix -keyalg RSA -keysize 2048 -validity 10000 \
        -storepass "$PASS" -keypass "$PASS" -dname "CN=Lyrix, O=theNuvex"
echo
echo "Add these as repository secrets (Settings > Secrets and variables > Actions):"
echo "  LYRIX_KEYSTORE_PASSWORD = the password you just typed"
echo "  LYRIX_KEY_ALIAS         = lyrix"
echo "  LYRIX_KEYSTORE_B64      = (everything between the lines)"
echo "-----"
base64 -w0 lyrix.keystore 2>/dev/null || base64 lyrix.keystore | tr -d '\n'
echo
echo "-----"
