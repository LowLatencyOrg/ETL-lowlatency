"""
LowLatency - Monitoramento contínuo de disponibilidade.
Dependências:
    pip install mysql-connector-python reportlab python-dotenv

Configuração opcional em .env:
    DB_HOST=localhost
    DB_PORT=3306
    DB_USER=root
    DB_PASSWORD=27102007
    DB_NAME=lowLatency
    FK_EMPRESA=1
    INTERVALO_RELATORIO_SEGUNDOS=120
    INTERVALO_MONITORAMENTO_SEGUNDOS=1
    PASTA_RELATORIOS=relatorios

Estrutura esperada:
    servidor(id_servidor, hostname, fk_empresa, fk_status)
    historico_disponibilidade(
        id_evento, fk_servidor, inicio_queda, fim_queda, duracao_segundos
    )

Execute:
    python monitoramento_relatorio.py
"""

import os
import random
import time
import requests
from datetime import datetime, timedelta
from pathlib import Path

import mysql.connector
from dotenv import load_dotenv


load_dotenv()

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": int(os.getenv("DB_PORT", "3306")),
    "user": os.getenv("DB_USER", "root"),
    "password": os.getenv("DB_PASSWORD", "27102007"),
    "database": os.getenv("DB_NAME", "lowLatency"),
}

FK_EMPRESA = int(os.getenv("FK_EMPRESA", "1"))
INTERVALO_RELATORIO = int(os.getenv("INTERVALO_RELATORIO_SEGUNDOS", "120"))
INTERVALO_MONITORAMENTO = float(
    os.getenv("INTERVALO_MONITORAMENTO_SEGUNDOS", "1")
)
PASTA_RELATORIOS = Path(os.getenv("PASTA_RELATORIOS", "relatorios"))


def conectar_banco():
    return mysql.connector.connect(**DB_CONFIG)


def carregar_servidores(cursor):
    cursor.execute(
        """
        SELECT id_servidor, hostname
        FROM servidor
        WHERE fk_empresa = %s
          AND fk_status = 1
        """,
        (FK_EMPRESA,),
    )
    servidores = cursor.fetchall()

    if not servidores:
        raise RuntimeError(
            f"Nenhum servidor ativo encontrado para a empresa {FK_EMPRESA}."
        )

    estados = {}

    for servidor in servidores:
        id_servidor = servidor["id_servidor"]
        estados[id_servidor] = {
            "hostname": servidor["hostname"],
            "heartbeat": True,
            "inicio_queda": None,
            "id_evento": None,
            "proxima_queda": time.time() + random.randint(15, 40),
            "tempo_recuperacao": None,
        }

    return estados


def recuperar_quedas_abertas(cursor, servidores_status):
    cursor.execute(
        """
        SELECT h.id_evento, h.fk_servidor, h.inicio_queda
        FROM historico_disponibilidade h
        JOIN servidor s ON s.id_servidor = h.fk_servidor
        WHERE h.fim_queda IS NULL
          AND s.fk_empresa = %s
        """,
        (FK_EMPRESA,),
    )

    for queda in cursor.fetchall():
        id_servidor = queda["fk_servidor"]

        if id_servidor in servidores_status:
            dados = servidores_status[id_servidor]
            dados["heartbeat"] = False
            dados["inicio_queda"] = queda["inicio_queda"]
            dados["id_evento"] = queda["id_evento"]
            dados["tempo_recuperacao"] = (
                time.time() + random.randint(5, 15)
            )


def atualizar_monitoramento(db, cursor, servidores_status):
    agora_epoch = time.time()

    for id_servidor, dados in servidores_status.items():

        if dados["heartbeat"]:
            if agora_epoch >= dados["proxima_queda"]:
                inicio_queda = datetime.now()

                cursor.execute(
                    """
                    INSERT INTO historico_disponibilidade
                        (fk_servidor, inicio_queda)
                    VALUES (%s, %s)
                    """,
                    (id_servidor, inicio_queda),
                )
                db.commit()

                dados["heartbeat"] = False
                dados["inicio_queda"] = inicio_queda
                dados["id_evento"] = cursor.lastrowid
                dados["tempo_recuperacao"] = (
                    agora_epoch + random.randint(5, 15)
                )

                print(
                    f"\nQUEDA! {dados['hostname']} ficou indisponível "
                    f"às {inicio_queda:%H:%M:%S}."
                )

        else:
            if agora_epoch >= dados["tempo_recuperacao"]:
                fim_queda = datetime.now()
                inicio_queda = dados["inicio_queda"]
                duracao = max(
                    0, int((fim_queda - inicio_queda).total_seconds())
                )

                cursor.execute(
                    """
                    UPDATE historico_disponibilidade
                    SET fim_queda = %s,
                        duracao_segundos = %s
                    WHERE id_evento = %s
                    """,
                    (fim_queda, duracao, dados["id_evento"]),
                )
                db.commit()

                print(
                    f"\nRECUPERAÇÃO! {dados['hostname']} voltou "
                    f"às {fim_queda:%H:%M:%S}. Duração: {duracao}s."
                )

                dados["heartbeat"] = True
                dados["inicio_queda"] = None
                dados["id_evento"] = None
                dados["tempo_recuperacao"] = None
                dados["proxima_queda"] = (
                    time.time() + random.randint(15, 40)
                )

    print("\n--- STATUS DOS SERVIDORES ---")
    for dados in servidores_status.values():
        status = "DISPONÍVEL" if dados["heartbeat"] else "INDISPONÍVEL"
        print(f"{dados['hostname']}: {status}")


def buscar_dados_relatorio(cursor, inicio_historico):
    cursor.execute(
        """
        SELECT id_servidor, hostname
        FROM servidor
        WHERE fk_empresa = %s
          AND fk_status = 1
        ORDER BY hostname
        """,
        (FK_EMPRESA,),
    )

    servidores = cursor.fetchall()

    cursor.execute(
        """
        SELECT
            h.id_evento,
            h.fk_servidor,
            h.inicio_queda,
            h.fim_queda
        FROM historico_disponibilidade h
        JOIN servidor s
            ON s.id_servidor = h.fk_servidor
        WHERE s.fk_empresa = %s
          AND s.fk_status = 1
          AND h.inicio_queda < NOW()
          AND (
              h.fim_queda IS NULL
              OR h.fim_queda > %s
          )
        ORDER BY h.inicio_queda DESC
        """,
        (FK_EMPRESA, inicio_historico),
    )

    eventos = cursor.fetchall()

    return servidores, eventos


def segundos_formatados(segundos):
    segundos = max(0, int(segundos))
    horas, resto = divmod(segundos, 3600)
    minutos, segundos = divmod(resto, 60)

    if horas:
        return f"{horas}h {minutos}min {segundos}s"
    if minutos:
        return f"{minutos}min {segundos}s"
    return f"{segundos}s"


def calcular_periodo(servidores, eventos, inicio, fim):

    duracao_periodo = (fim - inicio).total_seconds()

    resultados = []

    for servidor in servidores:

        id_servidor = servidor["id_servidor"]
        hostname = servidor["hostname"]

        eventos_servidor = [
            evento for evento in eventos
            if evento["fk_servidor"] == id_servidor
        ]

        tempo_indisponivel = 0
        total_quedas = 0
        historico_quedas = []

        for evento in eventos_servidor:

            inicio_queda = evento["inicio_queda"]
            fim_queda = evento["fim_queda"]

            # Verifica se a queda começou dentro do período.
            if inicio <= inicio_queda < fim:
                total_quedas += 1

            # Calcula somente a parte da queda dentro do período.
            inicio_intersecao = max(inicio_queda, inicio)

            fim_intersecao = min(
                fim_queda if fim_queda else fim,
                fim
            )

            if fim_intersecao <= inicio_intersecao:
                continue

            duracao = (
                fim_intersecao - inicio_intersecao
            ).total_seconds()

            tempo_indisponivel += duracao

            historico_quedas.append({
                "inicio": inicio_queda,
                "fim": fim_queda,
                "duracao": duracao
            })

        tempo_indisponivel = min(
            tempo_indisponivel,
            duracao_periodo
        )

        tempo_disponivel = (
            duracao_periodo - tempo_indisponivel
        )

        disponibilidade = (
            tempo_disponivel / duracao_periodo
        ) * 100 if duracao_periodo > 0 else 100

        # Verifica se existe alguma queda ainda aberta.
        status_atual = any(
            evento["fim_queda"] is None
            for evento in eventos_servidor
        )

        resultados.append({
            "id_servidor": id_servidor,
            "hostname": hostname,
            "status": (
                "INDISPONÍVEL"
                if status_atual
                else "DISPONÍVEL"
            ),
            "disponibilidade": disponibilidade,
            "quedas": total_quedas,
            "tempo_disponivel": tempo_disponivel,
            "tempo_indisponivel": tempo_indisponivel,
            "historico_quedas": historico_quedas
        })

    return resultados


def gerar_relatorio_texto(cursor):
    agora = datetime.now()
    inicio_dia = agora.replace(hour=0, minute=0, second=0, microsecond=0)

    # Só precisa do histórico de hoje (não busca mais 14 dias)
    servidores, eventos = buscar_dados_relatorio(cursor, inicio_dia)

    if not servidores:
        print("[AVISO] Nenhum servidor ativo encontrado.")
        return None

    diario = calcular_periodo(servidores, eventos, inicio_dia, agora)

    total_quedas = sum(s["quedas"] for s in diario)
    total_indisponivel = sum(s["tempo_indisponivel"] for s in diario)

    linhas = [
        f"*LOWLATENCY | DISPONIBILIDADE DE SERVIDORES* "
        f"({agora:%d/%m/%Y} às {agora:%H:%M:%S})",
        "",
    ]

    for s in diario:
        disp = f"{s['disponibilidade']:.2f}".replace(".", ",")

        linhas.append(
            f"*{s['hostname']}* | {disp}% | "
            f"{s['quedas']} queda(s) | "
            f"fora do ar: {segundos_formatados(s['tempo_indisponivel'])}"
        )

    linhas.extend([
        "",
        f"*Total do dia:* {total_quedas} queda(s) | "
        f"{segundos_formatados(total_indisponivel)} indisponível",
    ])

    url_dashboard = os.getenv("DASHBOARD_URL")
    if url_dashboard:
        linhas.append(f":page_facing_up: Relatório detalhado: {url_dashboard}")

    return "\n".join(linhas)

def enviar_slack(texto):

    webhook = os.getenv("SLACK_WEBHOOK_URL")

    if not webhook:
        print("[AVISO] SLACK_WEBHOOK_URL não configurada no .env")
        return

    payload = {
        "text": texto
    }

    resposta = requests.post(
        webhook,
        json=payload,
        timeout=15
    )

    if resposta.status_code != 200:
        raise RuntimeError(
            f"Slack recusou a mensagem: "
            f"{resposta.status_code} {resposta.text}"
        )

    print("[OK] Relatório de disponibilidade enviado ao Slack.")


def main():

    if INTERVALO_RELATORIO <= 0 or INTERVALO_MONITORAMENTO <= 0:
        raise ValueError(
            "Os intervalos configurados devem ser maiores que zero."
        )

    db = conectar_banco()
    cursor = db.cursor(dictionary=True)

    try:

        servidores_status = carregar_servidores(cursor)

        recuperar_quedas_abertas(
            cursor,
            servidores_status
        )

        proximo_relatorio = (
            time.monotonic() + INTERVALO_RELATORIO
        )

        print("\nMONITORAMENTO AUTOMÁTICO LOWLATENCY")
        print(f"Servidores monitorados: {len(servidores_status)}")
        print(
            f"Relatório enviado a cada "
            f"{INTERVALO_RELATORIO} segundos."
        )
        print("Pressione CTRL+C para encerrar.\n")

        while True:

            # Simulação original: não alterar.
            atualizar_monitoramento(
                db,
                cursor,
                servidores_status
            )

            # Geração e envio do relatório.
            if time.monotonic() >= proximo_relatorio:

                try:

                    texto = gerar_relatorio_texto(cursor)

                    if texto:
                        enviar_slack(texto)

                except Exception as erro:
                    print(
                        f"[ERRO AO GERAR/ENVIAR RELATÓRIO] {erro}"
                    )

                proximo_relatorio = (
                    time.monotonic() + INTERVALO_RELATORIO
                )

            time.sleep(INTERVALO_MONITORAMENTO)

    except KeyboardInterrupt:

        print("\nMonitoramento encerrado pelo usuário.")

    finally:

        cursor.close()
        db.close()


if __name__ == "__main__":
    main()