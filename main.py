import csv
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader

# ==============================================================================
# CONFIGURAÇÕES E CAMINHOS
# ==============================================================================
PASTA_DOWNLOADS = Path.home() / "Downloads" / "ENEMI_Anais"
PASTA_SELECIONADOS = PASTA_DOWNLOADS / "Selecionados_DUA"

PASTA_DOWNLOADS.mkdir(parents=True, exist_ok=True)
if PASTA_SELECIONADOS.exists():
    shutil.rmtree(PASTA_SELECIONADOS)
PASTA_SELECIONADOS.mkdir(parents=True, exist_ok=True)

ARQUIVO_SAIDA_DUA_CSV = PASTA_DOWNLOADS / "triagem_enemi_dua.csv"
ARQUIVO_LISTA_CSV = PASTA_DOWNLOADS / "titulos_autores_enemi.csv"
ARQUIVO_LISTA_TXT = PASTA_DOWNLOADS / "titulos_autores_enemi.txt"

EDICOES = {
    "2019": "https://www.sbembrasil.org.br/ocs/index.php/ENEMI/enemi2019/schedConf/presentations",
    "2020": "https://www.sbembrasil.org.br/ocs/index.php/ENEMI/enemi2020/schedConf/presentations",
    "2023": "https://www.sbembrasil.org.br/ocs/index.php/ENEMI/enemi2023/schedConf/presentations",
}

MAX_WORKERS = 8  # Número de downloads/leituras simultâneas (evita sobrecarregar o servidor)

# ==============================================================================
# REGEX PRÉ-COMPILADAS (executadas 1x na inicialização)
# ==============================================================================
RE_HIFEN_QUEBRA = re.compile(r"-\s*\n\s*")
RE_ESPACOS = re.compile(r"\s+")
RE_CHARS_INVALIDOS = re.compile(r'[\\/*?:"<>|]')
RE_LIMPA_TITULO = re.compile(r"\b(PDF|XML)\b.*")
RE_EXTRAI_AUTORES = re.compile(r"\b(?:PDF|XML)\b\s*(.*)")

RE_BLOCO_KW = re.compile(
    r"palavras[-\s]?chave[s]?\s*:?(.*?)(?:\.\s*(?:abstract|resumen|introdução|introducao|1\s*[\.\-–])|\n\s*\n|abstract|resumen|introdução|introducao|1\s*[\.\-–])",
    re.IGNORECASE | re.DOTALL,
)
RE_BLOCO_REF = re.compile(r"\brefer[êe]ncias(\s+bibliogr[áa]ficas)?\b", re.IGNORECASE)

RE_DESENHO_UNIVERSAL = re.compile(r"\bdesenho\s+universal\b", re.IGNORECASE)
RE_SIGLA_DUA = re.compile(r"\bD\.?U\.?A\.?\b")
RE_DESENHO = re.compile(r"\bdesenho\b", re.IGNORECASE)
RE_UNIVERSAL = re.compile(r"\buniversal\b", re.IGNORECASE)


# ==============================================================================
# FUNÇÕES AUXILIARES
# ==============================================================================
def limpar_texto(texto: str) -> str:
    texto = RE_HIFEN_QUEBRA.sub("", texto)
    return RE_ESPACOS.sub(" ", texto)


def nome_arquivo_seguro(titulo: str, indice: int) -> str:
    limpo = RE_CHARS_INVALIDOS.sub("", titulo).strip()
    limpo = RE_ESPACOS.sub(" ", limpo)[:80] or f"trabalho_{indice:03d}"
    return f"{indice:03d} - {limpo}.pdf"


def checar_bloco(bloco_orig: str, menciona_du: bool) -> list[str]:
    achados = []
    if RE_SIGLA_DUA.search(bloco_orig) and menciona_du:
        achados.append("DUA")
    if RE_DESENHO.search(bloco_orig):
        achados.append("desenho")
    if RE_UNIVERSAL.search(bloco_orig):
        achados.append("universal")
    return achados


def coletar_metadados_edicao(session: requests.Session, ano: str, url_anais: str) -> list[dict]:
    resp = session.get(url_anais, timeout=30)
    resp.encoding = "utf-8"
    soup = BeautifulSoup(resp.text, "html.parser")

    modalidade_atual = "Não identificada"
    itens_pagina = []
    urls_vistas = set()

    for elem in soup.find_all(["h3", "h4", "h5", "a"]):
        if elem.name in ("h3", "h4", "h5"):
            texto_cabecalho = elem.get_text(" ", strip=True)
            if texto_cabecalho:
                modalidade_atual = texto_cabecalho

        elif elem.name == "a" and (href := elem.get("href")) and "/paper/view/" in href:
            if href in urls_vistas:
                continue
            urls_vistas.add(href)

            mod_lower = modalidade_atual.lower()
            if not ("comunica" in mod_lower or "relato" in mod_lower):
                continue

            tabela = elem.find_parent("table") or elem.find_parent("tr") or elem.parent
            titulo_limpo, autores_limpos = "", ""

            if tabela:
                td_titulo = tabela.find("td", class_="tocTitle")
                td_autores = tabela.find("td", class_="tocAuthors")
                texto_bloco = tabela.get_text(" ", strip=True)

                titulo_limpo = (
                    td_titulo.get_text(" ", strip=True)
                    if td_titulo
                    else RE_LIMPA_TITULO.sub("", texto_bloco).strip()
                )

                if td_autores:
                    autores_limpos = RE_ESPACOS.sub(" ", td_autores.get_text(" ", strip=True))
                elif match_aut := RE_EXTRAI_AUTORES.search(texto_bloco):
                    autores_limpos = match_aut.group(1).strip()

            itens_pagina.append({
                "edicao": ano,
                "modalidade": modalidade_atual,
                "titulo": titulo_limpo,
                "autores": autores_limpos,
                "url": href.replace("/paper/view/", "/paper/download/"),
                "tipo": elem.get_text(strip=True).upper(),
            })

    return itens_pagina


def processar_trabalho(
    session: requests.Session, item: dict, indice: int, pasta_ano: Path
) -> dict | None:
    if item["tipo"] != "PDF":
        return None

    ano = item["edicao"]
    nome_pdf = nome_arquivo_seguro(item["titulo"], indice)
    caminho_pdf = pasta_ano / nome_pdf

    # Download apenas se ainda não existir localmente
    if not caminho_pdf.exists():
        try:
            r_pdf = session.get(item["url"], timeout=30)
            if "application/pdf" not in r_pdf.headers.get("Content-Type", ""):
                return None
            caminho_pdf.write_bytes(r_pdf.content)
        except Exception as e:
            print(f"  [Erro download] {item['url']}: {e}")
            return None

    # Leitura e filtragem do PDF
    try:
        reader = PdfReader(caminho_pdf)
        texto_bruto = "\n".join(page.extract_text() or "" for page in reader.pages)
        texto_orig = limpar_texto(texto_bruto)

        if len(texto_orig.strip()) < 100:
            return {"status": "vazio"}

        # Extrai apenas o trecho real de palavras-chave (evita falso positivo no resumo)
        match_kw = RE_BLOCO_KW.search(texto_orig[:4000])
        bloco_kw = match_kw.group(1) if match_kw else ""

        # Extrai a partir da última ocorrência de "Referências"
        matches_ref = list(RE_BLOCO_REF.finditer(texto_orig))
        bloco_ref = texto_orig[matches_ref[-1].end():] if matches_ref else texto_orig[-4000:]

        menciona_du = bool(RE_DESENHO_UNIVERSAL.search(texto_orig))

        achados_kw = checar_bloco(bloco_kw, menciona_du)
        achados_ref = checar_bloco(bloco_ref, menciona_du)

        if achados_kw or achados_ref:
            destino_copia = PASTA_SELECIONADOS / f"[{ano}] {nome_pdf}"
            shutil.copy2(caminho_pdf, destino_copia)

            return {
                "status": "encontrado",
                "dados": {
                    "edicao": ano,
                    "modalidade": item["modalidade"],
                    "arquivo": nome_pdf,
                    "titulo": item["titulo"],
                    "autores": item["autores"],
                    "palavras_chave_encontradas": ", ".join(achados_kw),
                    "referencias_encontradas": ", ".join(achados_ref),
                    "url": item["url"],
                },
            }
    except Exception as e:
        print(f"  [Erro leitura] {nome_pdf}: {e}")

    return None


# ==============================================================================
# EXECUÇÃO PRINCIPAL
# ==============================================================================
def main():
    inicio = time.perf_counter()
    resultados_dua = []
    todos_trabalhos = []
    pdfs_vazios = 0

    with requests.Session() as session:
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        })

        for ano, url_anais in EDICOES.items():
            print(f"\n{'='*60}\nAnalisando ENEMI {ano}...\n{'='*60}")
            pasta_ano = PASTA_DOWNLOADS / f"ENEMI_{ano}"
            pasta_ano.mkdir(parents=True, exist_ok=True)

            itens_pagina = coletar_metadados_edicao(session, ano, url_anais)
            todos_trabalhos.extend(itens_pagina)
            print(f"  Trabalhos catalogados na página: {len(itens_pagina)}")

            # Executa downloads e leitura de PDFs em paralelo
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
                futuros = {
                    executor.submit(processar_trabalho, session, item, i, pasta_ano): i
                    for i, item in enumerate(itens_pagina, start=1)
                }

                # Coleta os resultados preservando a ordem numérica original
                respostas_ordenadas = {}
                for futuro in as_completed(futuros):
                    idx = futuros[futuro]
                    respostas_ordenadas[idx] = futuro.result()

                for idx in sorted(respostas_ordenadas):
                    res = respostas_ordenadas[idx]
                    if not res:
                        continue
                    if res["status"] == "vazio":
                        pdfs_vazios += 1
                    elif res["status"] == "encontrado":
                        resultados_dua.append(res["dados"])

    # Salva CSV da triagem DUA
    with open(ARQUIVO_SAIDA_DUA_CSV, "w", newline="", encoding="utf-8-sig") as f_dua:
        campos_dua = [
            "edicao", "modalidade", "arquivo", "titulo", "autores",
            "palavras_chave_encontradas", "referencias_encontradas", "url",
        ]
        writer = csv.DictWriter(f_dua, fieldnames=campos_dua, delimiter=";")
        writer.writeheader()
        writer.writerows(resultados_dua)

    # Salva CSV completo de títulos e autores
    with open(ARQUIVO_LISTA_CSV, "w", newline="", encoding="utf-8-sig") as f_lista:
        campos_lista = ["edicao", "modalidade", "titulo", "autores"]
        writer = csv.DictWriter(f_lista, fieldnames=campos_lista, delimiter=";", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(todos_trabalhos)

    # Salva TXT organizado por edição
    with open(ARQUIVO_LISTA_TXT, "w", encoding="utf-8") as f_txt:
        for ano in EDICOES:
            trabalhos_ano = [t for t in todos_trabalhos if t["edicao"] == ano]
            f_txt.write(f"{'='*70}\nENEMI {ano} ({len(trabalhos_ano)} trabalhos)\n{'='*70}\n\n")
            for idx, t in enumerate(trabalhos_ano, start=1):
                f_txt.write(f"{idx:03d}. {t['titulo']}\n     Autores: {t['autores']}\n\n")

    duracao = time.perf_counter() - inicio
    print(f"\nConcluído em {duracao:.1f}s!")
    print(f"- Selecionados DUA: {len(resultados_dua)} (PDFs vazios/imagem ignorados: {pdfs_vazios})")
    print(f"- Pasta aberta: {PASTA_DOWNLOADS}")


if __name__ == "__main__":
    main()