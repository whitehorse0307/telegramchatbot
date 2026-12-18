import asyncio
import sys

import llm as bot


async def list_models():
    seen = set()
    for model in bot.MODELS:
        if model.provider in seen:
            continue
        seen.add(model.provider)
        try:
            page = await model.client.models.list()
            ids = sorted(m.id for m in page.data)
            if model.provider == "openrouter":
                ids = [i for i in ids if i.endswith(":free")]
            print(f"{model.provider}: {ids}")
        except Exception as e:
            print(f"{model.provider}: {type(e).__name__}: {str(e)[:200]}")


async def test_models():
    for model in bot.MODELS:
        try:
            resp = await model.client.chat.completions.create(
                model=model.name,
                messages=[{"role": "user", "content": "say hi in 3 words"}],
                max_tokens=1000,
            )
            print(f"OK    {model}: {(resp.choices[0].message.content or '').strip()!r}")
        except Exception as e:
            print(f"FAIL  {model}: {type(e).__name__}: {str(e)[:200]}")


asyncio.run(list_models() if "--list" in sys.argv else test_models())
