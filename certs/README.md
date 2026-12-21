# Certificates

Put the server's certificate and key here. Both files are gitignored.

| File | Content |
|---|---|
| `cert.pem` | The certificate for the server's hostname, followed by any intermediate certificates (full chain, PEM). |
| `key.pem` | Its private key (PEM, unencrypted). |

nginx reads them at start, so reload it after replacing them: `docker compose exec proxy nginx -s reload`.
