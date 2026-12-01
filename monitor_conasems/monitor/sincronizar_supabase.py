from __future__ import annotations

import os
import re
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import pandas as pd
import requests

# ============================================================
# CONFIGURAÇÃO
# ============================================================

ROOT = Path(__file__).resolve().parent
HISTORY_FILE = ROOT / "dados" / "historico.xlsx"

SUPABASE_URL = os.getenv(
    "SUPABASE_URL",
    "https://ndmuexdgukgfmzyoilda.supabase.co",
).rstrip("/")
SUPABASE_SECRET_KEY = os.getenv("SUPABASE_SECRET_KEY", "").strip()

TABLE_URL = f"{SUPABASE_URL}/rest/v1/publicacoes"
CHUNK_SIZE = 100
MAX_ATTEMPTS = 3
RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}

# Complementa dados de referência quando o CNES aparece no histórico.
CNES_CONHECIDOS = {
    "2409194": {
        "estabelecimento": "HOSPITAL DR LUIZ ANTONIO",
        "municipio": "NATAL/RN",
    },
}

# Campos opcionais não são enviados quando estão vazios. Isso evita apagar
# informações já preenchidas no Supabase com NULLs vindos de planilhas antigas.
CAMPOS_OPCIONAIS = {
    "orgao": "ÓRGÃO",
    "categoria": "CATEGORIA",
    "relevancia": "RELEVÂNCIA",
    "palavras": "PALAVRAS_ENCONTRADAS",
    "portaria": "PORTARIA",
    "cnes": "CNES",
    "municipio": "MUNICÍPIO",
    "valores": "VALORES",
    "resumo": "RESUMO",
    "coleta_em": "COLETA_EM",
    "estabelecimento": "ESTABELECIMENTO",
}

CAMPOS_ENRIQUECIDOS = ("cnes", "estabelecimento", "municipio")


def clean(value: Any) -> str | None:
    """Converte um valor em texto limpo ou None."""
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass

    result = str(value).strip()
    return result if result else None


def iso_date(value: Any) -> str | None:
    """Converte uma data para YYYY-MM-DD."""
    value = clean(value)
    if not value:
        return None

    parsed = pd.to_datetime(value, dayfirst=True, errors="coerce")
    if pd.isna(parsed):
        return None

    return parsed.strftime("%Y-%m-%d")


def normalize_cnes(value: str | None) -> str | None:
    """Normaliza CNES recebido como número com sufixo .0."""
    value = clean(value)
    if not value:
        return None

    match = re.fullmatch(r"(\d{7})(?:\.0+)?", value)
    return match.group(1) if match else value


def build_records(df: pd.DataFrame) -> tuple[list[dict[str, str]], int, int]:
    """Monta registros válidos, omite campos vazios e elimina LINKS duplicados."""
    required = ["FONTE", "DATA", "TÍTULO", "LINK"]
    missing = [column for column in required if column not in df.columns]
    if missing:
        raise SystemExit(f"Colunas obrigatórias ausentes no histórico: {missing}")

    by_link: dict[str, dict[str, str]] = {}
    ignored = 0
    duplicates = 0

    for _, row in df.iterrows():
        link = clean(row.get("LINK"))
        title = clean(row.get("TÍTULO"))
        publication_date = iso_date(row.get("DATA"))

        if not link or not title or not publication_date:
            ignored += 1
            continue

        # Estes campos estão sempre presentes em todos os objetos enviados.
        record: dict[str, str] = {
            "fonte": clean(row.get("FONTE")) or "CONASEMS",
            "data": publication_date,
            "titulo": title,
            "link": link,
        }

        # Adiciona apenas os campos opcionais que existem e têm conteúdo.
        for db_field, excel_field in CAMPOS_OPCIONAIS.items():
            if excel_field not in df.columns:
                continue

            value = clean(row.get(excel_field))
            if not value:
                continue

            if db_field == "cnes":
                value = normalize_cnes(value)
            if value:
                record[db_field] = value

        # Completa os dados do CNES conhecido sem sobrescrever informação
        # específica que já esteja preenchida na própria planilha.
        cnes = record.get("cnes")
        if cnes in CNES_CONHECIDOS:
            known = CNES_CONHECIDOS[cnes]
            record.setdefault("estabelecimento", known["estabelecimento"])
            record.setdefault("municipio", known["municipio"])

        # Consolida LINK repetido. Campos vazios de uma linha posterior não
        # apagam campos preenchidos em uma linha anterior.
        if link in by_link:
            duplicates += 1
            merged = dict(by_link[link])
            for key, value in record.items():
                if value:
                    merged[key] = value
            by_link[link] = merged
        else:
            by_link[link] = record

    records = list(by_link.values())
    records.sort(key=lambda item: (item.get("data", ""), item.get("link", "")))
    return records, ignored, duplicates


def group_by_shape(records: list[dict[str, str]]) -> dict[tuple[str, ...], list[dict[str, str]]]:
    """Agrupa objetos com exatamente as mesmas chaves (exigência do PostgREST)."""
    groups: dict[tuple[str, ...], list[dict[str, str]]] = defaultdict(list)
    for record in records:
        signature = tuple(sorted(record.keys()))
        groups[signature].append(record)
    return groups


def send_batch(
    batch: list[dict[str, str]],
    headers: dict[str, str],
    batch_number: int,
    batch_total: int,
) -> None:
    """Envia um lote e repete apenas em falhas temporárias/conexão."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = requests.post(
                TABLE_URL,
                params={"on_conflict": "link"},
                headers=headers,
                json=batch,
                timeout=(15, 90),
            )

            if 200 <= response.status_code < 300:
                print(
                    f"  Lote {batch_number}/{batch_total}: "
                    f"{len(batch)} registro(s) enviados."
                )
                return

            if response.status_code not in RETRYABLE_STATUS or attempt == MAX_ATTEMPTS:
                raise SystemExit(
                    f"Supabase respondeu HTTP {response.status_code}: "
                    f"{response.text[:1500]}"
                )

            wait = 2 ** (attempt - 1)
            print(
                f"  Supabase HTTP {response.status_code}; "
                f"nova tentativa em {wait}s ({attempt}/{MAX_ATTEMPTS})."
            )
            time.sleep(wait)

        except requests.RequestException as exc:
            if attempt == MAX_ATTEMPTS:
                raise SystemExit(f"Falha de conexão com o Supabase: {exc}")
            wait = 2 ** (attempt - 1)
            print(
                f"  Falha de conexão ({type(exc).__name__}); "
                f"nova tentativa em {wait}s ({attempt}/{MAX_ATTEMPTS})."
            )
            time.sleep(wait)


def main() -> None:
    if not SUPABASE_SECRET_KEY:
        raise SystemExit(
            "SUPABASE_SECRET_KEY não definida. "
            "Configure o Secret do GitHub Actions com a chave sb_secret_... do Supabase."
        )

    if not HISTORY_FILE.exists():
        raise SystemExit(f"Histórico não encontrado: {HISTORY_FILE}")

    print("=" * 68)
    print("SINCRONIZAÇÃO RADAR SUS → SUPABASE")
    print("=" * 68)
    print(f"Lendo histórico: {HISTORY_FILE}")

    try:
        df = pd.read_excel(HISTORY_FILE, dtype=str).fillna("")
    except Exception as exc:
        raise SystemExit(f"Não foi possível ler o histórico Excel: {exc}")

    if df.empty:
        raise SystemExit("O histórico Excel está vazio. Sincronização cancelada.")

    records, ignored, duplicates = build_records(df)
    if not records:
        raise SystemExit(
            "Nenhum registro válido foi montado. "
            "A sincronização foi interrompida para não indicar sucesso sem envio."
        )

    groups = group_by_shape(records)
    batches: list[list[dict[str, str]]] = []
    for signature in sorted(groups):
        group = groups[signature]
        for start in range(0, len(group), CHUNK_SIZE):
            batches.append(group[start : start + CHUNK_SIZE])

    headers = {
        "apikey": SUPABASE_SECRET_KEY,
        "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
        "User-Agent": "Radar-SUS-GitHub-Actions/2.0",
    }

    print(f"Linhas no Excel: {len(df)}")
    print(f"Registros válidos e únicos: {len(records)}")
    print(f"Linhas ignoradas por falta de dados essenciais: {ignored}")
    print(f"LINKs duplicados consolidados: {duplicates}")
    print(f"Grupos de formatos de campos: {len(groups)}")
    print(f"Lotes a enviar: {len(batches)}")

    total_sent = 0
    for number, batch in enumerate(batches, start=1):
        send_batch(batch, headers, number, len(batches))
        total_sent += len(batch)

    if total_sent != len(records):
        raise SystemExit(
            f"Sincronização incompleta: {total_sent}/{len(records)} registros enviados."
        )

    print("=" * 68)
    print(f"SINCRONIZAÇÃO CONCLUÍDA: {total_sent} registros enviados/atualizados.")
    print("Campos de análise gerencial não foram alterados.")
    print("=" * 68)


if __name__ == "__main__":
    main()
