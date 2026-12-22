"""embeddings — adapter NIM /embeddings (OpenAI-compatible), batch <=32.

Payload: {"input": [...], "model": model, "input_type": input_type,
"encoding_format": "float"}; respons dipetakan lewat field index supaya
urutan vektor identik dengan urutan teks masukan.
"""

from __future__ import annotations

import httpx

from core.nimmesh.adapters.chat import HttpCallError

BATCH_MAX = 32  # batas jumlah teks per request (kebijakan NIM)


async def embed_texts(
    client: httpx.AsyncClient,
    base_url: str,
    api_key: str,
    model: str,
    texts: list[str],
    input_type: str,
) -> list[list[float]]:
    """Embed daftar teks (batch <=32 per request) -> vektor per teks.

    Timeout total (embeddings_total_s) dibungkus oleh pemanggil (engine).
    """
    url = f"{base_url.rstrip('/')}/embeddings"
    headers = {"Authorization": f"Bearer {api_key}"}
    vectors: list[list[float]] = []
    for start in range(0, len(texts), BATCH_MAX):
        batch = texts[start : start + BATCH_MAX]
        payload = {
            "input": batch,
            "model": model,
            "input_type": input_type,
            "encoding_format": "float",
        }
        resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise HttpCallError(resp.status_code, resp.text[-300:])
        rows = sorted(resp.json().get("data", []), key=lambda d: d.get("index", 0))
        vecs = [[float(x) for x in r["embedding"]] for r in rows]
        if len(vecs) != len(batch):
            raise HttpCallError(
                resp.status_code, f"jumlah embedding {len(vecs)} != batch {len(batch)}"
            )
        vectors.extend(vecs)
    return vectors
