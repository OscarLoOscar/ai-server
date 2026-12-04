# Architecture and data boundaries

## Components

    Local browser
      |-- Admin Basic Auth / employee key --> Django key portal (127.0.0.1:8000)
      |                                             | issue / revoke
      |                                             v
      |                                      Hashed key + audit files
      |
      |-- JWT / signed staff cookie -------> FastAPI chat and retrieval (127.0.0.1:8100)
                                                    |-- validate/revoke key --> shared key files
                                                    |-- retrieve ------------> Chroma index
                                                    |                             ^
                                                    |                             |
                                                    |                         Demo files
                                                    |                         (synthetic only)
                                                    |-- model requests -------> Local Ollama
                                                    |-- read-only queries ---> SQLite / Excel cache

## Request and storage flow

1. A local administrator uses the Django portal to issue or revoke a staff key. The portal stores a hash and audit metadata; the plaintext key is returned once.
2. An employee submits a key to FastAPI. The API verifies it against the shared key store and issues a signed JWT for the chat interface.
3. The chat service retrieves relevant chunks from a single shared Chroma corpus and may call read-only SQL/Excel helpers.
4. Runtime keys, audit logs, databases, vector indexes, and generated sample documents live in ignored local data paths.

## Trust boundaries

- The browser to Django and browser to FastAPI interfaces are bound to localhost in the demo instructions.
- Django and FastAPI share the key store, so they must use the same local data and be run by a trusted operator.
- Ollama and Chroma are local supporting services. The demo does not provide a hardened network boundary for them.
- Authentication is at the application level. There is no per-document authorization: all authenticated chat users can query the same corpus.

## Deliberate limits

This is a portfolio demo with synthetic records. It has not been approved for company data or internet deployment. Production needs a real identity and role system, per-document ACL enforcement before retrieval, HTTPS, general API rate limiting, managed secrets, operational monitoring, and documented retention/deletion controls.
