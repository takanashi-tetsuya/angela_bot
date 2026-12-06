# Mem0 OSS

The Python `mem0` package was copied from the locally installed `mem0ai` 2.2.1 distribution, also used by the SENNMEM/Aevnema Mem0 integration. The upstream project is [mem0ai/mem0](https://github.com/mem0ai/mem0). Its Apache-2.0 license is included here. Angela's root `uv.lock` pins the runtime dependencies and uses this local directory for the Mem0 package.

Angela disables telemetry and automatic spaCy model downloads in this vendored copy. The application uses Mem0 with embedded Qdrant and supplies its embedding implementation at the application boundary.
