# Third-Party Notices & Attributions

This repository integrates and builds upon the following open-source projects (all MIT-licensed unless noted otherwise). We gratefully acknowledge every upstream author.

## 1. `zexadev/gemini-web2api-go` (MIT License)
- **Role**: Core Go reverse-proxy gateway (`gateway/`) and Chrome/Edge Cookie Sync extension (`sync-extension/`), based on `v4.37.0`.
- **Our v3.0 / v3.0.1 enhancements on top**:
  - `Helium` (`Mode=1`) canonical model exposure (`gemini-4-helium`, `gemini-4-helium-thinking`) and alias compatibility with `gemini-4-hydrogen` under `strict_model=true` (preserving cross-tier downgrade protection for `Neon` and `Carbon`).
  - 30-second first-byte timeout fast-fail (`FirstByteTimeoutError`) with one-shot account switch for text/tool turns (preserving long-running media generation tools).
  - 20-second idle connection cleanup + 350ms per-proxy burst staggering to prevent concurrent upstream stalls.
  - Integrated patches credited below.

## 2. `501NoClue/magpie-gemini-web` (MIT License)
- **Role**: `gemini-4-argon` / `gemini-4-argon-thinking` / `gemini-4-argon-thinking-medium` model family routing and parser support in `gateway/`.

## 3. `Mag1cFall/Gemini-Web2API` (MIT License)
- **Role**: Attachment upload SHA-256 content-addressable cache (`gateway/internal/app/upload_cache.go`) with 12-hour TTL and automatic retry-on-expiry to speed up repeated large-context turns.

## 4. `kids0cn/gemini-nano-banana-mcp` (MIT License)
- **Role**: Nano Banana 2K image generation MCP extensions (`aspect_ratio`, `transparent` background matting, `count` multi-image generation, `2K` upscale) in `gateway/internal/app/mcp.go`.

## 5. `Unnori/cortico-provider-gemini-gateway` (MIT License)
- **Role**: Inspiration for our Anthropic `/v1/messages` SSE translation layer (`tools/relay_anthropic.py`), `[cite:...]` inline citation cleanup (`tools/relay_cite.py`), and `web-quota-monitor` HTML fallback (`brokenQueries` cooldown) + `0.0001%` quota delta tracking.
