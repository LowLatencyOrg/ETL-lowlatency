"""Agente de monitoramento Linux: coleta psutil e persiste no MySQL."""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import mysql.connector
import psutil
from mysql.connector import MySQLConnection

from dotenv import load_dotenv
load_dotenv()



# ---------------------------------------------------------------------------
# CONFIGURAÇÕES: substitua os IDs 0 pelos IDs reais cadastrados no seu banco.
# ---------------------------------------------------------------------------

INTERVALO_SEGUNDOS = 5
INTERVALO_ATUALIZACAO_LIMITES = 300
CAMINHO_DISCO = os.getenv("DISK_PATH", "/")

# IDs da tabela alerta. Devem corresponder aos registros normal, alerta e crítico.
ID_ALERTA_NORMAL = 1
ID_ALERTA_ALERTA = 2
ID_ALERTA_CRITICO = 3

# IDs dos componentes (ex.: CPU, memória, disco e processos).
ID_COMPONENTE_CPU = 1
ID_COMPONENTE_MEMORIA = 2
ID_COMPONENTE_DISCO = 3
ID_COMPONENTE_PROCESSOS = 5

# IDs das métricas cadastradas na entidade metrica.
ID_METRICA_CPU_USO = 1
ID_METRICA_SOFTIRQ = 2
ID_METRICA_IOWAIT = 3
ID_METRICA_RAM_USO = 1
ID_METRICA_SWAP_USO = 4
ID_METRICA_DISCO_USO = 1
ID_METRICA_IOPS = 5
ID_METRICA_PROCESSOS_ZUMBIS = 11

# IDs das unidades de medida cadastradas no banco.
ID_UNIDADE_PERCENTUAL = 1
ID_UNIDADE_IOPS = 3
ID_UNIDADE_CONTAGEM = 2

MODO_DESENVOLVIMENTO = True
ID_SERVIDOR_FIXO = 1


@dataclass(frozen=True)
class MetricSpec:
    componente_id: int
    metrica_id: int
    unidade_id: int


def carregar_configuracao_metricas() -> dict[str, MetricSpec]:
    """Relaciona cada leitura aos IDs de componente, métrica e unidade."""
    specs = {
        "cpu_percent": MetricSpec(ID_COMPONENTE_CPU, ID_METRICA_CPU_USO, ID_UNIDADE_PERCENTUAL),
        "softirq_percent": MetricSpec(ID_COMPONENTE_CPU, ID_METRICA_SOFTIRQ, ID_UNIDADE_PERCENTUAL),
        "iowait_percent": MetricSpec(ID_COMPONENTE_CPU, ID_METRICA_IOWAIT, ID_UNIDADE_PERCENTUAL),
        "ram_percent": MetricSpec(ID_COMPONENTE_MEMORIA, ID_METRICA_RAM_USO, ID_UNIDADE_PERCENTUAL),
        "swap_percent": MetricSpec(ID_COMPONENTE_MEMORIA, ID_METRICA_SWAP_USO, ID_UNIDADE_PERCENTUAL),
        "disk_percent": MetricSpec(ID_COMPONENTE_DISCO, ID_METRICA_DISCO_USO, ID_UNIDADE_PERCENTUAL),
        "iops": MetricSpec(ID_COMPONENTE_DISCO, ID_METRICA_IOPS, ID_UNIDADE_IOPS),
        "zombie_count": MetricSpec(ID_COMPONENTE_PROCESSOS, ID_METRICA_PROCESSOS_ZUMBIS, ID_UNIDADE_CONTAGEM),
    }

    for nome, spec in specs.items():
        if min(spec.componente_id, spec.metrica_id, spec.unidade_id) <= 0:
            raise ValueError(
                f"Configure os IDs de componente, métrica e unidade da leitura '{nome}'. "
                "Os valores 0 são apenas marcadores."
            )
    return specs


def carregar_ids_alerta() -> dict[str, int]:
    ids = {
        "normal": ID_ALERTA_NORMAL,
        "alerta": ID_ALERTA_ALERTA,
        "critico": ID_ALERTA_CRITICO,
    }
    if any(valor <= 0 for valor in ids.values()) or len(set(ids.values())) != 3:
        raise ValueError("Configure os três IDs distintos da tabela alerta: normal, alerta e crítico.")
    return ids


def conectar_mysql() -> MySQLConnection:
    """Abre uma conexão usando variáveis de ambiente (não grave senhas no código)."""
    return mysql.connector.connect(
        host=os.getenv("DB_HOST", "44.206.205.13"),
        port=int(os.getenv("DB_PORT", "3306")),
        database=os.getenv("DB_NAME", "lowLatency"),
        user=os.getenv("DB_USER", "script_python_k"),
        password="Sptech#2026",
        connection_timeout=5,
        autocommit=False,
    )


# ---------------------------------------------------------------------------
# IDENTIFICAÇÃO DO SERVIDOR PELO MAC ADDRESS
# ---------------------------------------------------------------------------


def normalizar_mac(valor: str) -> Optional[str]:
    mac = re.sub(r"[^0-9a-fA-F]", "", valor).lower()
    if len(mac) != 12 or mac == "000000000000":
        return None
    return mac


def obter_macs_locais() -> list[str]:
    """Obtém MACs das interfaces locais; interfaces ativas são verificadas primeiro."""
    estatisticas = psutil.net_if_stats()
    candidatos: list[tuple[bool, str, str]] = []

    for interface, enderecos in psutil.net_if_addrs().items():
        if interface.lower() == "lo":
            continue

        ativa = bool(estatisticas.get(interface) and estatisticas[interface].isup)
        for endereco in enderecos:
            if endereco.family != psutil.AF_LINK:
                continue
            mac = normalizar_mac(endereco.address)
            if mac:
                candidatos.append((ativa, interface, mac))

    # Mantém a ordem: interfaces ativas primeiro e sem MACs duplicados.
    candidatos.sort(key=lambda item: (not item[0], item[1]))
    resultado: list[str] = []
    for _, _, mac in candidatos:
        if mac not in resultado:
            resultado.append(mac)
    return resultado


def localizar_servidor(conn: MySQLConnection) -> Optional[int]:

    if MODO_DESENVOLVIMENTO:
        logging.warning(
            "Modo de desenvolvimento ativo. Utilizando servidor fixo: %s",
            ID_SERVIDOR_FIXO
        )
        return ID_SERVIDOR_FIXO

    macs = obter_macs_locais()
    if not macs:
        logging.error("Não foi possível identificar um MAC address válido nas interfaces de rede.")
        return None

    placeholders = ", ".join(["%s"] * len(macs))
    sql = f"""
        SELECT id_servidor, mac_adress
        FROM servidor
        WHERE REPLACE(REPLACE(REPLACE(LOWER(mac_adress), ':', ''), '-', ''), '.', '')
              IN ({placeholders})
    """

    cursor = conn.cursor()
    try:
        cursor.execute(sql, tuple(macs))
        resultados = cursor.fetchall()
    finally:
        cursor.close()

    ids_encontrados = {int(linha[0]) for linha in resultados}
    if not ids_encontrados:
        logging.error(
            "Este servidor ainda não está cadastrado. Cadastre-o na dashboard antes de iniciar o monitoramento."
        )
        return None

    if len(ids_encontrados) > 1:
        raise RuntimeError(
            "Mais de um servidor foi associado aos MACs desta máquina. "
            "Revise os MAC addresses cadastrados na tabela servidor."
        )

    servidor_id = ids_encontrados.pop()
    logging.info("Servidor identificado no banco. id_servidor=%s", servidor_id)
    return servidor_id


# ---------------------------------------------------------------------------
# LIMITES E DISCRETIZAÇÃO DOS ALERTAS
# ---------------------------------------------------------------------------


def carregar_limites(
    conn: MySQLConnection,
    servidor_id: int,
    specs: dict[str, MetricSpec],
    alert_ids: dict[str, int],
) -> dict[str, dict[int, float]]:
    """Carrega os limites de alerta e crítico de cada métrica."""

    cursor = conn.cursor()

    try:
        cursor.execute(
            """
            SELECT fk_componente, fk_metrica, fk_alerta, valor
            FROM limite
            WHERE fk_servidor = %s
            """,
            (servidor_id,),
        )

        registros = cursor.fetchall()

    finally:
        cursor.close()

    limites: dict[str, dict[int, float]] = {}
    por_chave: dict[tuple[int, int], dict[int, float]] = {}

    for componente_id, metrica_id, alerta_id, valor in registros:
        chave = (int(componente_id), int(metrica_id))
        por_chave.setdefault(chave, {})[int(alerta_id)] = float(valor)

    # Exige apenas os limites de alerta e crítico.
    ids_necessarios = {
        alert_ids["alerta"],
        alert_ids["critico"]
    }

    for nome, spec in specs.items():
        valores = por_chave.get(
            (spec.componente_id, spec.metrica_id), {}
        )

        ausentes = ids_necessarios - set(valores)

        if ausentes:
            raise RuntimeError(
                f"Limites incompletos para '{nome}' no servidor {servidor_id}. "
                f"Faltam registros da tabela limite para fk_alerta={sorted(ausentes)}."
            )

        alerta = valores[alert_ids["alerta"]]
        critico = valores[alert_ids["critico"]]

        if not (alerta < critico):
            raise RuntimeError(
                f"Limites inválidos para '{nome}': "
                f"esperado alerta < crítico, "
                f"mas foram encontrados {alerta} e {critico}."
            )

        limites[nome] = valores

    logging.info("Limites de %d métricas carregados.", len(limites))

    return limites


def classificar_alerta(valor: float, limites: dict[int, float], alert_ids: dict[str, int]) -> int:
    """Retorna o ID do nível mais grave cujo limite inferior foi atingido."""
    if valor >= limites[alert_ids["critico"]]:
        return alert_ids["critico"]
    if valor >= limites[alert_ids["alerta"]]:
        return alert_ids["alerta"]
    return alert_ids["normal"]


# ---------------------------------------------------------------------------
# COLETA DE MÉTRICAS DO SISTEMA
# ---------------------------------------------------------------------------


class DiskIopsTracker:
    """Calcula IOPS a partir da variação dos contadores cumulativos do sistema."""

    def __init__(self) -> None:
        self.anterior = psutil.disk_io_counters(perdisk=False)
        self.instante_anterior = time.monotonic()

    def coletar(self) -> Optional[float]:
        atual = psutil.disk_io_counters(perdisk=False)
        agora = time.monotonic()

        if atual is None or self.anterior is None:
            self.anterior = atual
            self.instante_anterior = agora
            return None

        intervalo = agora - self.instante_anterior
        operacoes_atuais = atual.read_count + atual.write_count
        operacoes_anteriores = self.anterior.read_count + self.anterior.write_count
        diferenca = operacoes_atuais - operacoes_anteriores

        self.anterior = atual
        self.instante_anterior = agora

        if intervalo <= 0 or diferenca < 0:
            return None
        return diferenca / intervalo


def inicializar_cache_processos() -> dict[tuple[int, float], psutil.Process]:
    """Prepara os contadores de CPU por processo para evitar o primeiro valor 0 enganoso."""
    cache: dict[tuple[int, float], psutil.Process] = {}
    for processo in psutil.process_iter():
        try:
            chave = (processo.pid, processo.create_time())
            processo.cpu_percent(interval=None)  # Primeira chamada: inicializa o contador.
            cache[chave] = processo
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return cache


def coletar_processos(
    cache_anterior: dict[tuple[int, float], psutil.Process],
) -> tuple[int, list[dict[str, object]], dict[tuple[int, float], psutil.Process]]:
    """Conta zumbis e retorna os cinco processos com maior CPU (RAM é informação complementar)."""
    quantidade_zumbis = 0
    candidatos: list[dict[str, object]] = []
    novo_cache: dict[tuple[int, float], psutil.Process] = {}

    for processo_atual in psutil.process_iter():
        try:
            chave = (processo_atual.pid, processo_atual.create_time())
            processo = cache_anterior.get(chave)

            if processo is None:
                processo = processo_atual
                cpu = processo.cpu_percent(interval=None)  # Primeiro ciclo deste processo.
            else:
                cpu = processo.cpu_percent(interval=None)

            novo_cache[chave] = processo
            status = processo.status()
            if status == psutil.STATUS_ZOMBIE:
                quantidade_zumbis += 1
                continue

            ram = processo.memory_percent()
            try:
                usuario = processo.username()
            except (psutil.AccessDenied, psutil.NoSuchProcess):
                usuario = "desconhecido"
            try:
                nome_processo = processo.name()
            except psutil.AccessDenied:
                nome_processo = "desconhecido"

            candidatos.append(
                {
                    "pid": processo.pid,
                    "usuario": str(usuario)[:100],
                    "nome_processo": str(nome_processo)[:100],
                    "cpu": max(float(cpu), 0.0),
                    "ram": max(float(ram), 0.0),
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    # Ordenação principal por CPU; em empate, maior RAM vem primeiro.
    candidatos.sort(key=lambda item: (float(item["cpu"]), float(item["ram"])), reverse=True)
    return quantidade_zumbis, candidatos[:5], novo_cache


def coletar_metricas_sistema(
    disk_tracker: DiskIopsTracker,
    quantidade_zumbis: int,
) -> dict[str, Optional[float]]:
    """Coleta métricas globais. softirq/iowait podem não existir fora do Linux."""
    cpu_tempos = psutil.cpu_times_percent(interval=None)
    memoria = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disco = psutil.disk_usage(CAMINHO_DISCO)

    softirq = getattr(cpu_tempos, "softirq", None)
    iowait = getattr(cpu_tempos, "iowait", None)

    if softirq is None:
        logging.warning("A métrica softirq não está disponível neste sistema operacional; leitura ignorada.")
    if iowait is None:
        logging.warning("A métrica iowait não está disponível neste sistema operacional; leitura ignorada.")

    return {
        "cpu_percent": psutil.cpu_percent(interval=None),
        "softirq_percent": float(softirq) if softirq is not None else None,
        "iowait_percent": float(iowait) if iowait is not None else None,
        "ram_percent": float(memoria.percent),
        "swap_percent": float(swap.percent),
        "disk_percent": float(disco.percent),
        "iops": disk_tracker.coletar(),
        "zombie_count": float(quantidade_zumbis),
    }


# ---------------------------------------------------------------------------
# PERSISTÊNCIA
# ---------------------------------------------------------------------------


def persistir_ciclo(
    conn: MySQLConnection,
    servidor_id: int,
    instante: datetime,
    metricas: dict[str, Optional[float]],
    ranking: list[dict[str, object]],
    specs: dict[str, MetricSpec],
    limites: dict[str, dict[int, float]],
    alert_ids: dict[str, int],
) -> None:
    leituras = []
    for nome, valor in metricas.items():
        if valor is None:
            continue  # Não grava 0 artificial quando a métrica não está disponível.

        spec = specs[nome]
        alerta_id = classificar_alerta(float(valor), limites[nome], alert_ids)
        leituras.append(
            (
                servidor_id,
                spec.componente_id,
                spec.metrica_id,
                round(float(valor), 2),
                spec.unidade_id,
                instante,
                alerta_id,
            )
        )

    cursor = conn.cursor()
    try:
        if leituras:
            cursor.executemany(
                """
                INSERT INTO leitura
                    (fk_servidor, fk_componente, fk_metrica, valor,
                     fk_unidade_medida, dia_hora, fk_alerta)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                leituras,
            )

        dados_ranking = []
        for posicao, processo in enumerate(ranking, start=1):
            dados_ranking.append(
                (
                    servidor_id,
                    posicao,
                    int(processo["pid"]),
                    str(processo["usuario"])[:100],
                    str(processo["nome_processo"])[:100],
                    round(float(processo["cpu"]), 2),
                    round(float(processo["ram"]), 2),
                    instante,
                )
            )

        if dados_ranking:
            cursor.executemany(
                """
                INSERT INTO ranking_processos
                    (fk_servidor, posicao, pid, usuario,
                    nome_processo, cpu_porcent, ram_porcent, dia_hora)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    pid = VALUES(pid),
                    usuario = VALUES(usuario),
                    nome_processo = VALUES(nome_processo),
                    cpu_porcent = VALUES(cpu_porcent),
                    ram_porcent = VALUES(ram_porcent),
                    dia_hora = VALUES(dia_hora)
                """,
                dados_ranking,
            )

        # Remove posições que deixaram de existir (por exemplo, se houver só 3 processos).
        cursor.execute(
            "DELETE FROM ranking_processos WHERE fk_servidor = %s AND posicao > %s",
            (servidor_id, len(dados_ranking)),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()


def executar() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s: %(message)s",
    )

    specs = carregar_configuracao_metricas()
    alert_ids = carregar_ids_alerta()

    conn: Optional[MySQLConnection] = conectar_mysql()
    servidor_id = localizar_servidor(conn)
    if servidor_id is None:
        conn.close()
        return

    limites = carregar_limites(conn, servidor_id, specs, alert_ids)
    ultima_atualizacao_limites = time.monotonic()

    # Inicializa os contadores antes do primeiro intervalo de coleta.
    psutil.cpu_percent(interval=None)
    psutil.cpu_times_percent(interval=None)
    cache_processos = inicializar_cache_processos()
    disk_tracker = DiskIopsTracker()

    logging.info("Monitoramento iniciado para servidor %s; intervalo=%ss.", servidor_id, INTERVALO_SEGUNDOS)
    time.sleep(INTERVALO_SEGUNDOS)

    while True:
        inicio_ciclo = time.monotonic()
        try:
            if conn is None or not conn.is_connected():
                logging.warning("Conexão MySQL perdida. Tentando reconectar...")
                conn = conectar_mysql()
                servidor_reconectado = localizar_servidor(conn)
                if servidor_reconectado != servidor_id:
                    raise RuntimeError("Não foi possível confirmar o mesmo servidor após reconectar ao MySQL.")
                limites = carregar_limites(conn, servidor_id, specs, alert_ids)
                ultima_atualizacao_limites = time.monotonic()

            if time.monotonic() - ultima_atualizacao_limites >= INTERVALO_ATUALIZACAO_LIMITES:
                limites = carregar_limites(conn, servidor_id, specs, alert_ids)
                ultima_atualizacao_limites = time.monotonic()

            quantidade_zumbis, ranking, cache_processos = coletar_processos(cache_processos)
            metricas = coletar_metricas_sistema(disk_tracker, quantidade_zumbis)
            instante = datetime.now(timezone.utc).replace(tzinfo=None)  # DATETIME armazenado em UTC.

            persistir_ciclo(
                conn,
                servidor_id,
                instante,
                metricas,
                ranking,
                specs,
                limites,
                alert_ids,
            )
            logging.info(
                "Ciclo salvo: %d métricas, %d processos no ranking, %d zumbis.",
                sum(valor is not None for valor in metricas.values()),
                len(ranking),
                quantidade_zumbis,
            )

        except mysql.connector.Error as erro:
            logging.error("Erro no MySQL: %s", erro)
            if conn is not None:
                try:
                    conn.close()
                except mysql.connector.Error:
                    pass
            conn = None
        except Exception:
            logging.exception("Falha durante a coleta/persistência deste ciclo.")

        duracao = time.monotonic() - inicio_ciclo
        time.sleep(max(0.0, INTERVALO_SEGUNDOS - duracao))


if __name__ == "__main__":
    try:
        executar()
    except KeyboardInterrupt:
        logging.info("Monitoramento encerrado pelo usuário.")
