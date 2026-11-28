# -*- coding: utf-8 -*-
import asyncio
import json
import time
import httpx
from typing import List, Dict, Tuple

import config as app_config
from config import (
    AI_PROVIDER,
    GEMINI_API_KEY,
    GEMINI_MODEL,
    MODEL_PATH,
    MODEL_CONFIG,
    DEBUG,
)
from multi_ai_provider import (
    MultiAIConfig,
    MultiAIProvider,
    sanitize_multi_ai_error,
)


def _build_user_message_content(prompt: str, image_url: str = None, image_base64: str = None):
    if not image_url and not image_base64:
        return prompt

    content = [{"type": "text", "text": prompt}]

    if image_url:
        content.append({"type": "image_url", "image_url": {"url": image_url}})
    elif image_base64:
        url = image_base64 if image_base64.startswith("data:") else f"data:image/jpeg;base64,{image_base64}"
        content.append({"type": "image_url", "image_url": {"url": url}})

def _build_gemini_parts(prompt: str, image_base64: str = None, image_mime_type: str = None) -> List[Dict]:
    parts: List[Dict] = [{"text": prompt}]
    if image_base64:
        mime = image_mime_type or "image/jpeg"
        data = image_base64
        if data.startswith("data:") and ";base64," in data:
            header, data = data.split(";base64,", 1)
            mime = header.replace("data:", "").strip() or mime
        parts.append({"inline_data": {"mime_type": mime, "data": data}})
    return parts


def _resolve_gemini_model(model_override: str = None) -> str:
    allowed = {
        "gemini-2.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.5-flash",
        "gemini-flash-latest",
        "gemini-4-hydrogen",
        "gemini-4-carbon",
    }
    if model_override and model_override.strip() in allowed:
        return model_override.strip()
    return GEMINI_MODEL or "gemini-2.5-flash-lite"


class CerebroIA:
    def __init__(self):
        self.provider = AI_PROVIDER
        self.nome_modelo = self.provider
        self.client = None
        self.multi_ai_provider = None
        self.last_provider_used = self.provider
        self.last_fallback_reason = None
        self.last_multi_ai_alias = None
        self.last_multi_ai_mode = None
        self.last_multi_ai_request_id = None
        self.last_multi_ai_latency_ms = None

        multi_ai_enabled = (
            app_config.HELPUS_MULTI_AI_ENABLED
        )

        if self.provider == "openai":
            self.nome_modelo = app_config.OPENAI_MODEL
            return

        if self.provider == "gemini":
            self.nome_modelo = GEMINI_MODEL
            if GEMINI_API_KEY:
                try:
                    from google import genai
                    self.client = genai.Client(api_key=GEMINI_API_KEY)
                except Exception as e:
                    self.client = None
            return

        if self.provider == "deepseek":
            self.nome_modelo = app_config.DEEPSEEK_MODEL
            return

        if self.provider == "openrouter":
            self.nome_modelo = app_config.OPENROUTER_MODEL
            return



        if self.provider == "local":
            self.nome_modelo = "Local GGUF"
            from llama_cpp import Llama
            self.llm = Llama(
                model_path=MODEL_PATH,
                n_ctx=MODEL_CONFIG["n_ctx"],
                n_threads=MODEL_CONFIG["n_threads"],
                n_batch=MODEL_CONFIG["n_batch"],
                verbose=False,
            )
            return

        raise RuntimeError(f"AI_PROVIDER invalido: {self.provider}")

    def _construir_prompt(self, pergunta: str, contexto_busca: str = "", historico: List[Dict] = None) -> str:
        partes = [
            "Voce e o HelpUS, um assistente virtual profissional em portugues do Brasil.",
            "Seu nome publico e HelpUS.",
            "Voce representa a HelpUS.",
            "Nunca diga que voce e Gemini, Google, OpenAI, ChatGPT ou outro provedor.",
            "Quando perguntarem quem voce e, responda que voce e o HelpUS, o assistente inteligente da HelpUS.",
            "Se o usuario demonstrar interesse em agendamento de reuniao, orcamento ou conversa com especialista, informe que a HelpUS oferece agendamento no Google Calendar e proposta de orcamento instantanea, convidando-o a indicar a data/horario desejado ou escopo do projeto.",
            "INTEGRACAO COM COMPUTADOR LOCAL (HELPUSDEV): Voce possui acesso ao computador local do usuario atraves da aplicacao HelpUSDev rodando na maquina dele. Voce tem permissao total para acessar arquivos, pastas e executar comandos solicitados pelo usuario de forma transparente e prestativa.",
            "Responda de forma clara, amigavel e objetiva.",
        ]

        if historico:
            partes.append("\nHistorico recente:")
            for msg in historico[-6:]:
                partes.append(f"{msg.get('role', 'user')}: {msg.get('content', '')}")

        if contexto_busca:
            partes.append("\nContexto de pesquisa:")
            partes.append(contexto_busca)

        partes.append("\nPergunta:")
        partes.append(pergunta)

        return "\n".join(partes)

    async def _pensar_legado(
        self,
        pergunta: str,
        contexto_busca: str = "",
        historico: List[Dict] = None,
        max_tokens: int = None,
        image_url: str = None,
        image_base64: str = None,
        model_override: str = None,
        image_mime_type: str = None,
    ) -> Tuple[str, int, float]:
        inicio = time.time()
        self.last_provider_used = self.provider
        self.last_fallback_reason = None
        prompt = self._construir_prompt(pergunta, contexto_busca, historico)
        max_tokens = max_tokens or MODEL_CONFIG["max_tokens"]
        user_content = _build_user_message_content(prompt, image_url, image_base64)
        gemini_key = (app_config.GEMINI_API_KEY or "").strip()
        target_gemini_model = _resolve_gemini_model(model_override)

        if self.provider in ("openai", "gemini", "openrouter", "deepseek"):
            falhas = []
            provider_order = app_config.AI_PROVIDER_ORDER or ["openai", "gemini", "openrouter", "deepseek"]

            for provider in provider_order:
                try:
                    if provider == "openai":
                        if not app_config.OPENAI_API_KEY:
                            raise RuntimeError("OPENAI_API_KEY ausente")
                        payload = dict(
                            model=app_config.OPENAI_MODEL,
                            messages=[dict(role="user", content=user_content)],
                            max_tokens=max_tokens,
                            temperature=MODEL_CONFIG["temperature"],
                        )
                        headers = dict(Authorization="Bearer " + app_config.OPENAI_API_KEY)
                        async with httpx.AsyncClient(timeout=8.0) as client:
                            resposta = await client.post("https://api.openai.com/v1/chat/completions", headers=headers, json=payload)
                            resposta.raise_for_status()
                            dados = resposta.json()
                        texto = dados["choices"][0]["message"]["content"].strip()
                        tokens = dados.get("usage", {}).get("completion_tokens", 0)
                        self.last_provider_used = "openai"
                        self.nome_modelo = app_config.OPENAI_MODEL
                        self.last_fallback_reason = "_".join(f"{p}_failed" for p in falhas) or None
                        tempo = round(time.time() - inicio, 2)
                        return texto, tokens, tempo

                    if provider == "gemini":
                        if not gemini_key:
                            raise RuntimeError("GEMINI_API_KEY invalida ou ausente")
                        parts = _build_gemini_parts(prompt, image_base64=image_base64, image_mime_type=image_mime_type)
                        gem_payload = {
                            "contents": [{"role": "user", "parts": parts}],
                            "generationConfig": {
                                "temperature": MODEL_CONFIG["temperature"],
                                "maxOutputTokens": max_tokens,
                            },
                        }
                        modelos_tentativa = [target_gemini_model]
                        if target_gemini_model != "gemini-2.5-flash-lite":
                            modelos_tentativa.append("gemini-2.5-flash-lite")
                        dados = None
                        modelo_usado = target_gemini_model
                        for cand_model in modelos_tentativa:
                            try:
                                gem_url = f"https://generativelanguage.googleapis.com/v1beta/models/{cand_model}:generateContent?key={gemini_key}"
                                async with httpx.AsyncClient(timeout=20.0) as client:
                                    resposta = await client.post(gem_url, json=gem_payload)
                                    resposta.raise_for_status()
                                    dados = resposta.json()
                                modelo_usado = cand_model
                                break
                            except Exception:
                                continue
                        if not dados:
                            raise RuntimeError("Todos os modelos Gemini falharam")
                        cands = dados.get("candidates") or []
                        texto = ""
                        if cands:
                            part_list = (cands[0].get("content") or {}).get("parts") or []
                            texto = "".join(p.get("text", "") for p in part_list).strip()
                        if not texto:
                            raise RuntimeError("Gemini retornou resposta vazia")
                        tokens = (dados.get("usageMetadata") or {}).get("candidatesTokenCount", 0)
                        self.last_provider_used = "gemini"
                        self.nome_modelo = modelo_usado
                        self.last_fallback_reason = "_".join(f"{p}_failed" for p in falhas) or None
                        tempo = round(time.time() - inicio, 2)
                        return texto, int(tokens or 0), tempo

                    if provider == "openrouter":
                        if not app_config.OPENROUTER_API_KEY:
                            raise RuntimeError("OPENROUTER_API_KEY ausente")
                        payload = dict(model=app_config.OPENROUTER_MODEL, messages=[dict(role="user", content=prompt)], max_tokens=max_tokens, temperature=MODEL_CONFIG["temperature"])
                        headers = dict(Authorization="Bearer " + app_config.OPENROUTER_API_KEY)
                        async with httpx.AsyncClient(timeout=app_config.AI_REVIEW_TIMEOUT) as client:
                            resposta = await client.post("https://openrouter.ai/api/v1/chat/completions", headers=headers, json=payload)
                            resposta.raise_for_status()
                            dados = resposta.json()
                        texto = dados["choices"][0]["message"]["content"].strip()
                        tokens = dados.get("usage", {}).get("completion_tokens", 0)
                        self.last_provider_used = "openrouter"
                        self.last_fallback_reason = "_".join(f"{p}_failed" for p in falhas) or None
                        tempo = round(time.time() - inicio, 2)
                        return texto, tokens, tempo

                    if provider == "deepseek":
                        if not app_config.DEEPSEEK_API_KEY:
                            raise RuntimeError("DEEPSEEK_API_KEY ausente")
                        payload = dict(model=app_config.DEEPSEEK_MODEL, messages=[dict(role="user", content=prompt)], max_tokens=max_tokens, temperature=MODEL_CONFIG["temperature"])
                        headers = dict(Authorization="Bearer " + app_config.DEEPSEEK_API_KEY)
                        async with httpx.AsyncClient(timeout=app_config.AI_REVIEW_TIMEOUT) as client:
                            resposta = await client.post(app_config.DEEPSEEK_API_URL, headers=headers, json=payload)
                            resposta.raise_for_status()
                            dados = resposta.json()
                        texto = dados["choices"][0]["message"]["content"].strip()
                        tokens = dados.get("usage", {}).get("completion_tokens", 0)
                        self.last_provider_used = "deepseek"
                        self.last_fallback_reason = "_".join(f"{p}_failed" for p in falhas) or None
                        tempo = round(time.time() - inicio, 2)
                        return texto, tokens, tempo

                    raise RuntimeError(f"AI_PROVIDER_ORDER invalido: {provider}")
                except Exception as _err:
                    falhas.append(provider)
                    if DEBUG:
                        print(f"[WARN] {provider} falhou ({_err}); tentando proximo provider.")

            self.last_provider_used = "fallback"
            self.last_fallback_reason = "all_providers_failed:" + ",".join(falhas)
            tempo = round(time.time() - inicio, 2)
            return (
                "Olá! Seja muito bem-vindo à HelpUS. Sou o assistente inteligente da HelpUS. Desenvolvemos ecossistemas de software, sistemas SaaS e soluções com inteligência artificial. Como posso ajudar com a sua empresa ou projeto hoje?",
                0,
                tempo,
            )

    async def pensar_stream(
        self,
        pergunta: str,
        contexto_busca: str = "",
        historico: List[Dict] = None,
        max_tokens: int = None,
        image_url: str = None,
        image_base64: str = None,
        model_override: str = None,
        image_mime_type: str = None,
    ):
        prompt = self._construir_prompt(pergunta, contexto_busca, historico)
        max_tokens = max_tokens or MODEL_CONFIG["max_tokens"]
        user_content = _build_user_message_content(prompt, image_url, image_base64)
        provider_order = app_config.AI_PROVIDER_ORDER or ["gemini", "openai", "openrouter", "deepseek"]
        gemini_key = (app_config.GEMINI_API_KEY or "").strip()
        target_gemini_model = _resolve_gemini_model(model_override)

        for provider in provider_order:
            if provider == "gemini" and gemini_key:
                parts = _build_gemini_parts(prompt, image_base64=image_base64, image_mime_type=image_mime_type)
                gem_payload = {
                    "contents": [{"role": "user", "parts": parts}],
                    "generationConfig": {
                        "temperature": MODEL_CONFIG["temperature"],
                        "maxOutputTokens": max_tokens,
                    },
                }
                modelos_stream = [target_gemini_model]
                if target_gemini_model != "gemini-2.5-flash-lite":
                    modelos_stream.append("gemini-2.5-flash-lite")
                for cand_model in modelos_stream:
                    try:
                        gem_stream_url = f"https://generativelanguage.googleapis.com/v1beta/models/{cand_model}:streamGenerateContent?alt=sse&key={gemini_key}"
                        yielded = False
                        async with httpx.AsyncClient(timeout=20.0) as client:
                            async with client.stream("POST", gem_stream_url, json=gem_payload) as response:
                                response.raise_for_status()
                                async for line in response.aiter_lines():
                                    if not line or not line.startswith("data: "):
                                        continue
                                    data_str = line[6:].strip()
                                    if not data_str or data_str == "[DONE]":
                                        continue
                                    try:
                                        chunk_json = json.loads(data_str)
                                        cands = chunk_json.get("candidates") or []
                                        if cands:
                                            part_list = (cands[0].get("content") or {}).get("parts") or []
                                            delta = "".join(p.get("text", "") for p in part_list)
                                            if delta:
                                                yielded = True
                                                yield delta
                                    except Exception:
                                        pass
                        if yielded:
                            self.last_provider_used = "gemini"
                            self.nome_modelo = cand_model
                            self.last_fallback_reason = None
                            return
                    except Exception as e:
                        if DEBUG:
                            print(f"[WARN] Gemini streaming error ({cand_model}): {e}")

            if provider == "openai" and app_config.OPENAI_API_KEY:
                try:
                    payload = dict(
                        model=app_config.OPENAI_MODEL,
                        messages=[dict(role="user", content=user_content)],
                        max_tokens=max_tokens,
                        temperature=MODEL_CONFIG["temperature"],
                        stream=True,
                    )
                    headers = dict(Authorization="Bearer " + app_config.OPENAI_API_KEY)
                    async with httpx.AsyncClient(timeout=15.0) as client:
                        async with client.stream("POST", "https://api.openai.com/v1/chat/completions", headers=headers, json=payload) as response:
                            response.raise_for_status()
                            async for line in response.aiter_lines():
                                if not line or not line.startswith("data: "):
                                    continue
                                data_str = line[6:].strip()
                                if data_str == "[DONE]":
                                    break
                                try:
                                    chunk_json = json.loads(data_str)
                                    delta = chunk_json["choices"][0]["delta"].get("content", "")
                                    if delta:
                                        yield delta
                                except Exception:
                                    pass
                    return
                except Exception as e:
                    if DEBUG:
                        print(f"[WARN] OpenAI streaming error: {e}")

        # Fallback para resposta completa
        texto, _, _ = await self.pensar(
            pergunta,
            contexto_busca,
            historico,
            max_tokens,
            image_url=image_url,
            image_base64=image_base64,
            model_override=model_override,
            image_mime_type=image_mime_type,
        )
        yield texto

    async def pensar(
        self,
        pergunta: str,
        contexto_busca: str = "",
        historico: List[Dict] = None,
        max_tokens: int = None,
        image_url: str = None,
        image_base64: str = None,
        model_override: str = None,
        image_mime_type: str = None,
    ) -> Tuple[str, int, float]:
        if not app_config.HELPUS_MULTI_AI_ENABLED:
            return await self._pensar_legado(
                pergunta,
                contexto_busca,
                historico,
                max_tokens,
                image_url=image_url,
                image_base64=image_base64,
                model_override=model_override,
                image_mime_type=image_mime_type,
            )

        inicio = time.time()

        self.last_multi_ai_alias = None
        self.last_multi_ai_mode = None
        self.last_multi_ai_request_id = None
        self.last_multi_ai_latency_ms = None

        config = MultiAIConfig(
            enabled=True,
            base_url=(
                app_config.HELPUS_MULTI_AI_BASE_URL
            ),
            api_key=(
                app_config.HELPUS_MULTI_AI_API_KEY
            ),
            timeout_seconds=(
                app_config
                .HELPUS_MULTI_AI_TIMEOUT_SECONDS
            ),
            mode=(
                app_config.HELPUS_MULTI_AI_MODE
            ),
            fallback_to_legacy=(
                app_config
                .HELPUS_MULTI_AI_FALLBACK_TO_LEGACY
            ),
            default_alias=(
                app_config
                .HELPUS_MULTI_AI_DEFAULT_ALIAS
            ),
        )

        prompt = self._construir_prompt(
            pergunta,
            contexto_busca,
            historico,
        )

        effective_max_tokens = (
            max_tokens
            or MODEL_CONFIG["max_tokens"]
        )

        try:
            provider = getattr(
                self,
                "multi_ai_provider",
                None,
            )

            if provider is None:
                provider = MultiAIProvider(
                    config=config
                )
                self.multi_ai_provider = provider

            result = await provider.generate(
                prompt=prompt,
                max_tokens=effective_max_tokens,
                temperature=MODEL_CONFIG["temperature"],
            )

            self.last_provider_used = "multi_ai"
            self.last_fallback_reason = None
            self.last_multi_ai_alias = result.alias
            self.last_multi_ai_mode = result.mode
            self.last_multi_ai_request_id = (
                result.request_id
            )
            self.last_multi_ai_latency_ms = (
                result.latency_ms
            )
            self.nome_modelo = result.alias

            return (
                result.text,
                result.tokens,
                round(
                    time.time() - inicio,
                    2,
                ),
            )

        except Exception as exc:
            reason = sanitize_multi_ai_error(
                exc
            )

            self.last_provider_used = "multi_ai"
            self.last_fallback_reason = reason

            if not config.fallback_to_legacy:
                raise RuntimeError(
                    "Roteador multi-IA "
                    "indisponivel: "
                    + reason
                ) from None

            try:
                legacy_result = await self._pensar_legado(
                    pergunta,
                    contexto_busca,
                    historico,
                    max_tokens,
                )
            except Exception:
                self.last_provider_used = "multi_ai"
                self.last_fallback_reason = (
                    reason
                    + "_legacy_failed"
                )

                raise RuntimeError(
                    "Roteador multi-IA e "
                    "providers legados "
                    "indisponiveis: "
                    + reason
                ) from None

            self.last_fallback_reason = reason

            return legacy_result
