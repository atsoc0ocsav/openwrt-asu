# Certificates

Put the server's certificate and key here. Both files are gitignored.

| File | Content |
|---|---|
| `cert.pem` | The certificate for `ASU_HOSTNAME`, followed by any intermediate certificates (full chain, PEM). |
| `key.pem` | Its private key (PEM, unencrypted). |

Caddy reads them at start, so restart it after replacing them: `docker compose restart caddy`.
