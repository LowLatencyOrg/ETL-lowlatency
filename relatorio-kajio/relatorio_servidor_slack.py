"""lowLatency: relatório analítico PDF das últimas 24 horas de um servidor.
Python 3.10+. Gera PDF em memória e envia ao Slack, sem salvar PDF local.
Executar: python relatorio_servidor_slack.py --servidor 1
Modo demonstração (envia PDF com dados simulados ao Slack):
python relatorio_servidor_slack.py --demo
"""
from __future__ import annotations

import argparse
import math
import os
import sys
import unicodedata
from datetime import datetime, timezone
from io import BytesIO
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image, PageBreak, LongTable

# CONFIGURAÇÃO: ajuste a frequência Java se for diferente de 5 segundos.
PERIODO_HORAS = 24
ESTADOS = ['normal', 'alerta', 'critico', 'sem dados']
ROTULOS = ['Normal', 'Alerta', 'Crítico', 'Sem dados']
CORES = ['#16805D', '#D89C25', '#C43F43', '#C7CED8']
NAVY = '#14283F'
COLUNAS = ['id_leitura', 'fk_componente', 'fk_metrica', 'componente', 'metrica', 'unidade', 'dia_hora', 'valor', 'estado']


def normalizar(s):
    return ''.join(c for c in unicodedata.normalize('NFKD', str(s).lower()) if not unicodedata.combining(c)).strip()


def chave(r):
    # Uso (%) tem o mesmo id_metrica em CPU, RAM e disco.
    return (int(r['fk_componente']), int(r['fk_metrica']))


def top5(nome):
    return 'top5' in normalizar(nome).replace(' ', '') or 'top 5' in normalizar(nome)


def consultar_banco(args, inicio, fim):
    """Somente SELECT; nenhuma alteração no banco ou nos agentes."""
    import mysql.connector
    from dotenv import load_dotenv
    load_dotenv()
    if not os.getenv('DB_USER', 'script_python_ka'):
        raise ValueError('Defina DB_USER no .env ou no ambiente.')
    conn = mysql.connector.connect(host=os.getenv('DB_HOST', '44.206.205.13'),
        port=int(os.getenv('DB_PORT', '3306')), database=os.getenv('DB_NAME', 'lowLatency'),
        user=os.getenv('DB_USER', 'script_python_ka'), password=os.getenv('DB_PASSWORD', 'Sptech#2026'), connection_timeout=10)
    cursor = conn.cursor(dictionary=True)
    try:
        conn.start_transaction(consistent_snapshot=True, readonly=True)
        cursor.execute('''SELECT s.id_servidor, s.hostname, e.nome_fantasia AS empresa
            FROM servidor s JOIN empresa e ON e.id_empresa=s.fk_empresa
            WHERE s.id_servidor=%s''', (args.servidor,))
        servidor = cursor.fetchone()
        if servidor is None:
            raise ValueError(f'Servidor {args.servidor} não encontrado.')
        cursor.execute('''SELECT scm.fk_componente, scm.fk_metrica, c.nome AS componente,
            m.descricao AS metrica, scm.ativo
            FROM servidor_componente_metrica scm
            JOIN componente c ON c.id_componente=scm.fk_componente
            JOIN metrica m ON m.id_metrica=scm.fk_metrica
            WHERE scm.fk_servidor=%s''', (args.servidor,))
        configuracao = cursor.fetchall()
        # DATETIME não contém fuso: converte os limites para o fuso em que o agente gravou.
        tz = ZoneInfo(args.fuso_banco)
        ini_db = inicio.tz_convert(tz).tz_localize(None).to_pydatetime()
        fim_db = fim.tz_convert(tz).tz_localize(None).to_pydatetime()
        cursor.execute('''SELECT l.id_leitura, l.fk_componente, l.fk_metrica,
            c.nome AS componente, m.descricao AS metrica, u.descricao AS unidade,
            l.dia_hora, l.valor, a.descricao AS estado
            FROM leitura l
            JOIN componente c ON c.id_componente=l.fk_componente
            JOIN metrica m ON m.id_metrica=l.fk_metrica
            JOIN unidade_medida u ON u.id_unidade=l.fk_unidade_medida
            JOIN alerta a ON a.id_alerta=l.fk_alerta
            WHERE l.fk_servidor=%s AND l.dia_hora >= %s AND l.dia_hora < %s
            ORDER BY l.dia_hora, l.id_leitura''', (args.servidor, ini_db, fim_db))
        dados = pd.DataFrame(cursor.fetchall(), columns=COLUNAS)
        if not dados.empty:
            dados['dia_hora'] = pd.to_datetime(dados['dia_hora']).dt.tz_localize(tz).dt.tz_convert('UTC')
        return servidor, configuracao, dados
    finally:
        cursor.close()
        conn.close()


def dados_demo(args, inicio, fim):
    """Dados artificiais reproduzíveis. Não acessa o banco."""
    rng = np.random.default_rng(42)
    specs = [(1,1,'cpu','Uso (%)','%',35,70,90),
             (1,2,'cpu','Interrupções de software (%)','%',2,8,15),
             (1,3,'cpu','IOWait','%',2,8,16),
             (2,1,'ram','Uso (%)','%',55,75,90),
             (2,4,'ram','Uso da SWAP (%)','%',3,10,20),
             (3,1,'disco','Uso (%)','%',65,80,95),
             (3,5,'disco','IOPS (MB/s)','MB/s',250,650,1100),
             (4,6,'rede','Pacotes Enviados (KB)','KB',150,450,700),
             (4,7,'rede','Pacotes Recebidos (KB)','KB',180,500,850),
             (4,8,'rede','Pacotes Perdidos','INT',0,5,15),
             (4,9,'rede','Pacotes com Erro','INT',0,3,10),
             (5,11,'processos','Processos zumbis','INT',0,2,5)]
    frames, config = [], []
    for c,m,comp,met,un,base,alerta,critico in specs:
        intervalo = args.intervalo_java if comp=='rede' else args.intervalo_python
        t = pd.date_range(inicio, fim, freq=f'{intervalo}s', inclusive='left')
        h = (t-inicio).total_seconds()/3600
        carga = np.maximum(0, np.sin(h*1.3))*.12
        carga += ((h>7)&(h<7.4))*.95 + ((h>16)&(h<16.2))*.7
        valor = np.maximum(0, base+(critico-base)*carga+rng.normal(0,max(.2,base*.025),len(t)))
        if un == 'INT': valor = np.round(valor)
        estado = np.where(valor>=critico,'critico',np.where(valor>=alerta,'alerta','normal'))
        f = pd.DataFrame(dict(fk_componente=c,fk_metrica=m,componente=comp,metrica=met,
                              unidade=un,dia_hora=t,valor=valor,estado=estado))
        f = f.loc[~((h>11)&(h<11.12))].copy()
        frames.append(f)
        config.append(dict(fk_componente=c,fk_metrica=m,componente=comp,metrica=met,ativo=1))
    d=pd.concat(frames,ignore_index=True); d['id_leitura']=np.arange(len(d))
    return dict(id_servidor=args.servidor, hostname='matching-engine-01 (simulado)', empresa='B3 - demonstração'),config,d


def preparar(dados, config, inicio, fim, args):
    """Separa as séries por componente + métrica, incluindo métricas ativas sem dados."""
    d = dados.copy()
    d['valor'] = pd.to_numeric(d['valor'], errors='coerce')
    d['dia_hora'] = pd.to_datetime(d['dia_hora'], utc=True)
    d['estado'] = d['estado'].map(normalizar)
    d.loc[~d['estado'].isin(ESTADOS[:3]), 'estado'] = 'sem dados'
    d = d.loc[~d['metrica'].map(top5).astype(bool) & d['dia_hora'].between(inicio,fim,inclusive='left')].copy()
    invalidas = int((~np.isfinite(d['valor'])).sum())
    d = d.loc[np.isfinite(d['valor'])].copy()
    d.sort_values(['dia_hora','id_leitura'], inplace=True)
    antes = len(d)
    d.drop_duplicates(['fk_componente','fk_metrica','dia_hora'],keep='last',inplace=True)
    duplicadas = antes-len(d)
    # Configuração atual não é histórico de ativação/desativação.
    cfg = {chave(r):r for r in config if not top5(r['metrica'])}
    grupos = {tuple(k):g.copy() for k,g in d.groupby(['fk_componente','fk_metrica'])}
    keys = set(grupos) | {k for k,r in cfg.items() if r['ativo']}
    series = []
    for k in sorted(keys):
        g = grupos.get(k, d.iloc[:0].copy())
        info = cfg.get(k, g.iloc[0] if len(g) else {})
        comp, met = str(info['componente']), str(info['metrica'])
        esperado = k in cfg and bool(cfg[k]['ativo'])
        intervalo = args.intervalo_java if normalizar(comp)=='rede' else args.intervalo_python
        un = ', '.join(sorted(set(g['unidade'].dropna().astype(str)))) or '-'
        # IOPS do agente psutil = operações/s, embora o cadastro antigo diga MB/s.
        if normalizar(comp)=='disco' and 'iops' in normalizar(met):
            met = 'IOPS'; un = 'op/s' if len(g) else '-'
        if normalizar(comp)=='rede' and 'kb' in normalizar(met):
            met = met.replace('Pacotes Enviados','Dados enviados').replace('Pacotes Recebidos','Dados recebidos')
        rotulo = f'{comp.upper()} / {met}'
        serie = dict(key=k,comp=comp.upper(),met=met,nome=rotulo,un=un,esperado=esperado,
                     intervalo=intervalo,g=g,mista=g['unidade'].nunique()>1)
        series.append(serie)
    return d,series,duplicadas,invalidas


def analisar_serie(s, inicio, fim):
    """Estimativa temporal por último valor conhecido, sem atravessar lacunas longas."""
    g=s['g']; passo=s['intervalo']; duracao=(fim-inicio).total_seconds()
    t=(g['dia_hora']-inicio).dt.total_seconds().to_numpy(dtype=float)
    prox=np.r_[t[1:],duracao] if len(t) else np.array([])
    # Pequeno atraso é tolerado (1,5 ciclos). Lacuna longa: só um ciclo é conhecido.
    final=np.minimum(prox,np.where(prox-t<=1.5*passo,prox,t+passo))
    if len(t): final[-1]=min(duracao,t[-1]+passo)
    cod=g['estado'].map(dict(zip(ESTADOS,range(4)))).to_numpy(dtype=int)
    tempo=np.array([np.sum((final-t)[cod==i]) for i in range(3)])
    tempo=np.r_[tempo,max(0,duracao-tempo.sum())]
    s.update(t=t,final=final,cod=cod,tempo=tempo)
    # Intervalos sem leitura, incluindo início e fim; não equivalem a downtime.
    lacunas=np.r_[t[0],np.maximum(0,t[1:]-final[:-1]),duracao-final[-1]] if len(t) else np.array([duracao])
    s['maior_lacuna']=float(lacunas.max())
    s['cobertura']=100*(duracao-tempo[3])/duracao
    s['contagens']=[int(np.sum(cod==i)) for i in range(4)]
    s['esperadas']=math.ceil(duracao/passo)
    s['ausentes']=max(0,s['esperadas']-len(g))
    s['estatisticas']=[g['valor'].min(),g['valor'].mean(),g['valor'].max(),g['valor'].quantile(.95)] if len(g) and not s['mista'] else [np.nan]*4
    # Agrupa alerta + crítico consecutivos; normal ou lacuna fecha o episódio.
    eventos=[]; i=0
    while i<len(t):
        if cod[i] not in (1,2): i+=1; continue
        j=i
        while j+1<len(t) and cod[j+1] in (1,2) and abs(final[j]-t[j+1])<1e-7: j+=1
        if j+1<len(t) and cod[j+1]==0 and abs(final[j]-t[j+1])<1e-7:
            status='Normalizou'
        elif j==len(t)-1 and duracao-t[j]<=1.5*passo:
            status='Aberta no fim'
        else: status='Sem confirmação'
        eventos.append(dict(nome=s['nome'],inicio=inicio+pd.Timedelta(seconds=t[i]),
                            fim=inicio+pd.Timedelta(seconds=final[j]),duracao=float(final[j]-t[i]),
                            gravidade=ROTULOS[int(cod[i:j+1].max())],pico=float(g['valor'].iloc[i:j+1].max()) if not s['mista'] else np.nan,
                            unidade=s['un'],leituras=j-i+1,status=status))
        i=j+1
    return eventos


def analisar_componentes(series, duracao):
    """Tempo por componente: maior gravidade conhecida; normal só se todas as séries conhecidas."""
    resultado=[]
    for comp in sorted({s['comp'] for s in series}):
        ss=[s for s in series if s['comp']==comp]
        ativas=[s for s in ss if s['esperado']] or ss
        bordas=np.unique(np.concatenate([np.array([0.,duracao])]+[v for s in ativas for v in (s['t'],s['final'])]))
        x=bordas[:-1]; tamanhos=np.diff(bordas); estados=[]
        for s in ativas:
            idx=np.searchsorted(s['t'],x,side='right')-1
            e=np.full(len(x),3,dtype=int)
            if len(s['t']):
                ok=(idx>=0)&(x<s['final'][np.maximum(idx,0)])
                e[ok]=s['cod'][idx[ok]]
            estados.append(e)
        arr=np.vstack(estados)
        c=np.where((arr==2).any(axis=0),2,np.where((arr==1).any(axis=0),1,np.where((arr==0).all(axis=0),0,3)))
        tempos=np.array([tamanhos[c==i].sum() for i in range(4)])
        cont=np.sum([s['contagens'] for s in ss],axis=0)
        validos=int(sum(cont[:3])); ruins=int(cont[1]+cont[2]); taxa=100*ruins/validos if validos else None
        resultado.append(dict(comp=comp,cont=cont,validos=validos,ruins=ruins,taxa=taxa,tempos=tempos))
    return sorted(resultado,key=lambda r:(-r['ruins'],-r['cont'][2],r['comp']))


def correlacoes(series):
    """Pearson sobre médias de 1 min; sem interpolação nem preenchimento artificial."""
    por_nome={}
    for s in series:
        comp,met=normalizar(s['comp']),normalizar(s['met']); g=s['g']
        if g.empty or s['mista']: continue
        if comp=='cpu': nome='softirq' if ('interrup' in met or 'softirq' in met) else 'iowait' if 'iowait' in met.replace(' ','') else 'cpu' if 'uso' in met else None
        elif comp=='ram': nome='swap' if 'swap' in met else 'ram' if 'uso' in met else None
        elif comp=='disco': nome='iops' if 'iops' in met else 'disco' if 'uso' in met else None
        elif comp=='rede': nome='perdas' if 'perdid' in met else 'erros' if 'erro' in met else 'enviados' if 'enviado' in met else 'recebidos' if 'recebido' in met else None
        else: nome=None
        if nome is None: continue
        g=g[g['estado'].isin(ESTADOS[:3])].set_index('dia_hora').copy()
        g['anormal']=g['estado'].isin(['alerta','critico'])
        b=g.resample('1min').agg(valor=('valor','mean'),n=('valor','size'),anormal=('anormal','mean'))
        minimo=max(1,math.ceil(60/s['intervalo']*.5))
        por_nome[nome]=b[b['n']>=minimo][['valor','anormal']]
    regras=[('iowait','iops','Espera por I/O e atividade de disco','Possível pressão no subsistema de armazenamento. Verificar latência e fila de I/O.'),
            ('ram','swap','RAM e SWAP','Possível pressão de memória. Verificar memória disponível e paginação.'),
            ('softirq','recebidos','SoftIRQ e dados recebidos','Possível sobrecarga de processamento de rede. Verificar interrupções e interfaces.'),
            ('softirq','enviados','SoftIRQ e dados enviados','Possível sobrecarga de processamento de rede. Verificar interrupções e interfaces.'),
            ('recebidos','perdas','Dados recebidos e perdas','Possível congestionamento ou saturação. Verificar buffers, interfaces e contadores.'),
            ('enviados','perdas','Dados enviados e perdas','Possível congestionamento ou saturação. Verificar buffers, interfaces e contadores.'),
            ('perdas','erros','Perdas e erros de rede','Possível problema de interface, driver ou enlace. Verificar contadores de erros.'),
            ('cpu','iowait','CPU e espera por I/O','CPU e I/O simultaneamente anormais. Investigar pressão de processamento e armazenamento.')]
    resultados=[]
    for a,b,titulo,hipotese in regras:
        r=None; n=0; juntos=0; evid=[]
        if a in por_nome and b in por_nome:
            p=por_nome[a].join(por_nome[b],lsuffix='_a',rsuffix='_b',how='inner'); n=len(p)
            mask=(p['anormal_a']>=.5)&(p['anormal_b']>=.5)
            juntos=int(mask.sum()); evid=list(p.index[mask][:3])
            if n>=20 and p['valor_a'].nunique()>1 and p['valor_b'].nunique()>1:
                r=float(p['valor_a'].corr(p['valor_b']))
        # Uma associação sem estados anormais não é, por si só, problema.
        if n<20: conclusao='Amostra insuficiente para diagnóstico estatístico.'
        elif juntos>=3: conclusao=hipotese
        elif r is None: conclusao='Série constante ou variabilidade insuficiente; sem evidência de anormalidade conjunta persistente.'
        else: conclusao='Sem evidência de anormalidade conjunta persistente pelo critério adotado.'
        resultados.append(dict(titulo=titulo,r=r,n=n,juntos=juntos,evid=evid,conclusao=conclusao))
    return resultados

# ---------------------------------------------------------------------------
# APRESENTAÇÃO: PDF, tabelas paginadas e gráficos
# ---------------------------------------------------------------------------
def num(v, casas=2):
    if v is None or not np.isfinite(v): return '-'
    return f'{v:,.{casas}f}'.replace(',', '@').replace('.', ',').replace('@','.')


def tempo(seg):
    seg=max(0,int(round(seg))); h,resto=divmod(seg,3600); m,s=divmod(resto,60)
    return f'{h:02d}:{m:02d}:{s:02d}'


def data(t, tz, curta=False):
    return t.tz_convert(tz).strftime('%d/%m %H:%M:%S' if curta else '%d/%m/%Y %H:%M:%S')


def grafico_horas(horas):
    fig, ax = plt.subplots(figsize=(9,2.8))
    x=np.arange(len(horas)); a=horas['alerta']; c=horas['critico']
    ax.bar(x,a,color=CORES[1],label='Alerta'); ax.bar(x,c,bottom=a,color=CORES[2],label='Crítico')
    ax.set_xticks(x[::2], [t.strftime('%d/%m %Hh') for t in horas.index[::2]],rotation=40,ha='right',fontsize=8)
    ax.set_ylabel('Leituras'); ax.legend(frameon=False,loc='upper right',ncol=2,fontsize=9)
    ax.grid(axis='y',alpha=.18); ax.set_axisbelow(True)
    ax.spines[['top','right']].set_visible(False); fig.tight_layout()
    buf=BytesIO(); fig.savefig(buf,format='png',dpi=160); plt.close(fig); buf.seek(0); return buf


def grafico_estados(componentes):
    fig,ax=plt.subplots(figsize=(9,2.5)); nomes=[c['comp'] for c in componentes]
    t=np.array([c['tempos'] for c in componentes])/3600; left=np.zeros(len(nomes))
    for i,label in enumerate(ROTULOS):
        ax.barh(nomes,t[:,i],left=left,color=CORES[i],label=label,height=.64); left+=t[:,i]
    ax.set_xlim(0,24); ax.set_xticks(range(0,25,4)); ax.set_xlabel('Horas no período'); ax.invert_yaxis()
    ax.legend(loc='upper center',bbox_to_anchor=(.5,-.25),ncol=4,frameon=False,fontsize=9)
    ax.spines[['top','right','left']].set_visible(False); fig.tight_layout()
    buf=BytesIO(); fig.savefig(buf,format='png',dpi=160,bbox_inches='tight'); plt.close(fig); buf.seek(0); return buf


def gerar_pdf(servidor, d, series, eventos, componentes, correl, inicio, fim, args, duplicadas, invalidas):
    """Gera o PDF em memória e devolve seus bytes, sem usar o disco."""
    tz=ZoneInfo(args.fuso_relatorio); largura=A4[0]-72
    styles={
        'title':ParagraphStyle('title',fontName='Helvetica-Bold',fontSize=26,leading=30,textColor=colors.HexColor(NAVY),spaceAfter=12),
        'h':ParagraphStyle('h',fontName='Helvetica-Bold',fontSize=15,leading=19,textColor=colors.HexColor(NAVY),spaceBefore=14,spaceAfter=8,keepWithNext=True),
        'sub':ParagraphStyle('sub',fontName='Helvetica-Bold',fontSize=11,leading=14,textColor=colors.HexColor(NAVY),spaceBefore=8,spaceAfter=5,keepWithNext=True),
        'body':ParagraphStyle('body',fontName='Helvetica',fontSize=10,leading=14,textColor=colors.HexColor('#26394D'),spaceAfter=7),
        'small':ParagraphStyle('small',fontName='Helvetica',fontSize=8.3,leading=11,textColor=colors.HexColor('#536579'),spaceAfter=6),
        'cell':ParagraphStyle('cell',fontName='Helvetica',fontSize=8,leading=10,textColor=colors.HexColor('#26394D')),
        'head':ParagraphStyle('head',fontName='Helvetica-Bold',fontSize=8,leading=10,textColor=colors.white),
    }
    story=[]
    def p(s,style='body'): story.append(Paragraph(escape(str(s)),styles[style]))
    def h(s): p(s,'h')
    def table(headers, rows, widths):
        if not rows: p('Nenhum registro para apresentar.'); return
        cells=[[Paragraph(escape(str(v)),styles['head']) for v in headers]]
        cells.extend([[Paragraph(escape(str(v)),styles['cell']) for v in row] for row in rows])
        t=LongTable(cells,colWidths=[largura*w/sum(widths) for w in widths],repeatRows=1,hAlign='LEFT')
        t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor(NAVY)),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,colors.HexColor('#F0F4F8')]),('VALIGN',(0,0),(-1,-1),'TOP'),('TOPPADDING',(0,0),(-1,-1),6),('BOTTOMPADDING',(0,0),(-1,-1),6),('LEFTPADDING',(0,0),(-1,-1),6),('RIGHTPADDING',(0,0),(-1,-1),6),('LINEBELOW',(0,-1),(-1,-1),.5,colors.HexColor('#D5DFE7'))]))
        story.append(t); story.append(Spacer(1,8))
    total=len(d); cont=d['estado'].value_counts(); norm=int(cont.get('normal',0)); al=int(cont.get('alerta',0)); cr=int(cont.get('critico',0)); validos=norm+al+cr
    esperadas=[s for s in series if s['esperado']]; cobertura=np.mean([s['cobertura'] for s in esperadas]) if esperadas else None
    ruim=next((c for c in componentes if c['ruins']>0),None)
    p('LOWLATENCY  /  DIAGNÓSTICO DE INFRAESTRUTURA','small')
    p('Relatório de monitoramento', 'title')
    p(f"Servidor: {servidor['hostname']}  |  ID {servidor['id_servidor']}  |  {servidor['empresa']}")
    p(f'Período: {data(inicio,tz)} a {data(fim,tz)} ({args.fuso_relatorio}) · últimas 24 horas','small')
    if args.demo: p('DEMONSTRAÇÃO - todos os dados são simulados; não representam a B3.','sub')
    h('01  Resumo executivo')
    situacao='Sem dados classificados' if not validos else 'Foram observadas leituras críticas' if cr else 'Foram observadas leituras em alerta' if al else 'Nenhuma leitura anormal observada'
    p(situacao,'sub')
    table(['Leituras válidas','Normal','Alerta','Crítico'],[[num(validos,0),f'{num(norm,0)} ({num(100*norm/validos if validos else None,1)}%)',num(al,0),num(cr,0)]],[1,1.4,1,1])
    table(['Componente com mais leituras anormais','Ocorrências por métrica','Cobertura temporal média'],[[ruim['comp'] if ruim else '-',num(len(eventos),0),num(cobertura,1)+'%' if cobertura is not None else 'Indeterminada']],[2,1.3,1.5])
    if ruim: p(f"Prioridade de investigação: {ruim['comp']}, com {num(ruim['ruins'],0)} leituras anormais ({num(ruim['taxa'],1)}% das leituras classificadas desse componente).")
    if not validos: p('Não é possível avaliar a saúde do servidor no período por falta de dados classificados.')
    elif cobertura is None or cobertura<95: p('A cobertura é insuficiente ou indeterminada pelo critério de 95%; ausência de alerta não garante funcionamento normal.')
    p(f'Total de registros utilizáveis: {num(total,0)}; sem classificação reconhecida: {num(total-validos,0)}. Estados históricos são os registrados em leitura.fk_alerta, sem reclassificar por limites atuais.','small')
    h('02  Resumo estatístico das métricas')
    table(['Componente / métrica','Unid.','N','Mín.','Média','Máx.','P95'],[[s['nome'],s['un'],num(len(s['g']),0),*[num(v) for v in s['estatisticas']]] for s in series],[3.1,.75,.85,.95,.95,.95,.95])
    p('P95: valor abaixo do qual se encontram aproximadamente 95% das amostras. Estatísticas por leitura; não há substituição de dados ausentes por zero. Unidades mistas bloqueiam estatísticas da série.','small')
    story.append(PageBreak())
    h('03  Ranking dos componentes problemáticos')
    table(['Componente','Normal','Alerta','Crítico','Anormais','% anormais'],[[c['comp'],*[num(v,0) for v in c['cont'][:3]],num(c['ruins'],0),num(c['taxa'],1)+'%' if c['taxa'] is not None else '-'] for c in componentes],[1.5,1,1,1,1,1.2])
    p('Ordenação por quantidade absoluta de leituras anormais (desempate por críticos), como na dashboard. A proporção usa apenas leituras classificadas e permite comparar componentes com números diferentes de métricas. Leituras não são incidentes.','small')
    h('04  Tempo em cada estado')
    if componentes:
        story.append(Image(grafico_estados(componentes),width=largura,height=145))
    table(['Componente','Normal','Alerta','Crítico','Sem dados'],[[c['comp'],*[tempo(v) for v in c['tempos']]] for c in componentes],[1.4,1,1,1,1])
    p('O estado do componente é o pior estado observado nas métricas atualmente ativas (ou nas observadas, se não houver ativas). Só é normal se todas as métricas consideradas estiverem normais; uma leitura crítica prevalece mesmo com outra métrica ausente.','small')
    p('Detalhamento por métrica','sub')
    table(['Métrica','Normal','Alerta','Crítico','Sem dados'],[[s['nome'],*[tempo(v) for v in s['tempo']]] for s in series],[2.6,1,1,1,1])
    p('Duração estimada em HH:MM:SS. Uma leitura vale até a seguinte se o intervalo for de até 1,5 ciclo; acima disso, vale apenas um ciclo. A última vale no máximo um ciclo. O início sem leitura e as lacunas ficam sem dados. Não é medida de disponibilidade/SLA.','small')
    h('05  Horários com maior concentração de problemas')
    horas_idx=pd.date_range(inicio.tz_convert(tz).floor('h'),fim.tz_convert(tz).ceil('h'),freq='h',inclusive='left')
    horas=pd.DataFrame(0,index=horas_idx,columns=ESTADOS[:3])
    if validos:
        hdata=d[d['estado'].isin(ESTADOS[:3])].copy(); hdata['hora']=hdata['dia_hora'].dt.tz_convert(tz).dt.floor('h')
        horas=hdata.groupby(['hora','estado']).size().unstack(fill_value=0).reindex(index=horas_idx,columns=ESTADOS[:3],fill_value=0)
    horas['anormais']=horas['alerta']+horas['critico']; horas['total']=horas[ESTADOS[:3]].sum(axis=1)
    story.append(Image(grafico_horas(horas),width=largura,height=165))
    top=horas[horas['anormais']>0].sort_values(['anormais','critico'],ascending=False).head(5)
    table(['Faixa horária (início)','Alerta','Crítico','Total anormal','% anormal'],[[t.strftime('%d/%m %H:%M'),num(r.alerta,0),num(r.critico,0),num(r.anormais,0),num(100*r.anormais/r.total,1)+'%'] for t,r in top.iterrows()],[1.8,1,1,1.2,1.2])
    p('Faixas de hora do relógio local; a primeira e a última podem ser parciais. Barras zero também podem representar ausência de coleta.','small')
    h('06  Histórico consolidado de ocorrências')
    crit=sum(e['gravidade']=='Crítico' for e in eventos)
    p(f'{num(len(eventos),0)} ocorrências detectadas por métrica; {num(crit,0)} atingiram estado crítico. Ordenadas por início (mais recentes primeiro).')
    p('Alerta e crítico consecutivos da mesma métrica formam uma ocorrência; retorno ao normal ou lacuna interrompe o agrupamento. O fim é estimado; sem confirmação não significa normalização. Ocorrências podem começar antes do período e não equivalem a chamados ITIL.','small')
    rows=[[e['nome'],data(e['inicio'],tz,True),data(e['fim'],tz,True),tempo(e['duracao']),e['gravidade'],num(e['pico'])+' '+e['unidade'],num(e['leituras'],0),e['status']] for e in sorted(eventos,key=lambda e:e['inicio'],reverse=True)]
    table(['Métrica','Início','Fim estim.','Duração','Nível','Pico','N','Situação'],rows,[2.1,1.05,1.05,.85,.8,.9,.4,1.1])
    h('07  Correlação e possíveis causas')
    p('O coeficiente de Pearson (r) varia de -1 a +1 e mede associação linear. São usadas médias de 1 minuto, com pelo menos 50% das amostras esperadas por métrica no minuto, e no mínimo 20 minutos simultâneos. Não há interpolação.')
    table(['Par de métricas','Pearson r','Min. em comum','Min. anormais juntos'],[[r['titulo'],num(r['r']),num(r['n'],0),num(r['juntos'],0)] for r in correl],[3,1,1.2,1.5])
    p('Minutos anormais juntos: pelo menos metade das leituras de cada métrica estava em alerta ou crítico no mesmo minuto. Hipóteses são geradas se houver 20 minutos comuns e pelo menos 3 minutos anormais juntos (não necessariamente consecutivos). Critérios heurísticos, não testes de causalidade.','small')
    for r in correl:
        if r['n']>=20 and r['juntos']>=3:
            p(r['titulo'],'sub'); p(r['conclusao']); p('Exemplos de minutos: '+', '.join(data(t,tz,True) for t in r['evid']), 'small')
    if not any(r['n']>=20 and r['juntos']>=3 for r in correl): p('Nenhuma hipótese atingiu o critério de coocorrência. Consulte os dados e os logs antes de concluir que não houve problemas.')
    p('IOPS é tratado como operações/s porque o agente Python divide o número de operações pelo intervalo; o cadastro SQL antigo pode estar como MB/s. As métricas de rede em KB são volume por intervalo, não contagem de pacotes.','small')
    h('08  Qualidade do monitoramento')
    p(f'Frequência configurada para este relatório: Python {args.intervalo_python}s; Java/rede {args.intervalo_java}s. Cobertura é uma estimativa do tempo com estado conhecido, não disponibilidade do servidor.')
    table(['Métrica ativa','Esperadas','Recebidas','Faltam*','Cobertura','Maior lacuna'],[[s['nome'],num(s['esperadas'],0),num(len(s['g']),0),num(s['ausentes'],0),num(s['cobertura'],1)+'%',tempo(s['maior_lacuna'])] for s in esperadas],[2.8,1,1,1,1,1.2])
    p('* Faltam = máximo(esperadas - recebidas, 0); estimativa sensível a variações no intervalo de captura. Maior lacuna inclui início/fim do período e exclui a duração nominal atribuída à última leitura antes de uma interrupção.','small')
    if not esperadas: p('Nenhuma métrica ativa foi encontrada na configuração atual. Não é possível calcular cobertura esperada global.')
    if any(not s['esperado'] for s in series): p('Métricas observadas mas não ativas na configuração atual (incluídas na análise histórica, excluídas da expectativa de coleta): '+', '.join(s['nome'] for s in series if not s['esperado']))
    p(f'Registros repetidos por métrica e segundo descartados: {num(duplicadas,0)} (mantido maior id_leitura). Valores inválidos descartados: {num(invalidas,0)}.','small')
    p('A tabela servidor_componente_metrica contém o estado de ativação atual; sem histórico de ativação, presume-se que a configuração estava vigente nas 24 horas. Top5 Processos é excluído porque é persistido em tabela de snapshot. Uma métrica indisponível no SO pode aparecer como ausência de coleta.','small')
    def rodape(canvas,doc):
        canvas.saveState(); w,h=A4
        canvas.setStrokeColor(colors.HexColor('#D5DFE7')); canvas.line(36,36,w-36,36)
        canvas.setFont('Helvetica',8); canvas.setFillColor(colors.HexColor('#536579'))
        canvas.drawString(36,23,'lowLatency | '+('DADOS SIMULADOS' if args.demo else 'Relatório interno de monitoramento'))
        canvas.drawRightString(w-36,23,f'Página {doc.page}'); canvas.restoreState()
    buffer_pdf = BytesIO()
    doc=SimpleDocTemplate(buffer_pdf,pagesize=A4,leftMargin=36,rightMargin=36,topMargin=35,bottomMargin=48,title='lowLatency - Relatório de monitoramento',author='lowLatency')
    doc.build(story,onFirstPage=rodape,onLaterPages=rodape)
    pdf = buffer_pdf.getvalue()
    buffer_pdf.close()
    return pdf


def configuracao_slack():
    """Valida as credenciais antes de consultar o banco e gerar o relatório."""
    token = os.getenv('SLACK_BOT_TOKEN', '').strip()
    canal = os.getenv('SLACK_CHANNEL_ID', '').strip()
    if not token or not canal:
        raise ValueError('Defina SLACK_BOT_TOKEN e SLACK_CHANNEL_ID no .env.')
    if not token.startswith('xoxb-'):
        raise ValueError('SLACK_BOT_TOKEN deve ser o Bot User OAuth Token (xoxb-...).')
    if not canal.startswith(('C', 'G')) or not canal.isalnum():
        raise ValueError('SLACK_CHANNEL_ID deve ser o ID do canal, não o nome #canal.')
    return token, canal


def enviar_slack(pdf, nome_arquivo, servidor, inicio, fim, args, token, canal):
    """Envia os bytes do PDF como arquivo ao Slack, sem criar arquivo local."""
    from slack_sdk import WebClient
    from slack_sdk.errors import SlackApiError

    tz = ZoneInfo(args.fuso_relatorio)
    # Escapa campos vindos do banco para não criar menções ou links Slack acidentais.
    hostname = escape(str(servidor['hostname']))
    empresa = escape(str(servidor['empresa']))
    mensagem = (
        f"*{'[DEMONSTRAÇÃO] ' if args.demo else ''}lowLatency | Relatório de monitoramento*\n"
        f"Servidor: {hostname} (ID {servidor['id_servidor']})\n"
        f"Empresa: {empresa}\n"
        f"Período: {data(inicio, tz)} a {data(fim, tz)} ({args.fuso_relatorio})\n"
        "Segue o relatório analítico das últimas 24 horas em PDF."
    )
    if args.demo:
        mensagem += "\nDados simulados; não representam o ambiente real."

    client = WebClient(token=token, timeout=60)
    try:
        resposta = client.files_upload_v2(
            channel=canal,
            file=pdf,  # bytes do PDF, não caminho de um arquivo
            filename=nome_arquivo,
            title=nome_arquivo,
            initial_comment=mensagem,
            request_file_info=False,  # dispensa a permissão adicional files:read
        )
    except SlackApiError as erro:
        codigo = erro.response.get('error', 'erro_desconhecido')
        dicas = {
            'invalid_auth': 'Confira o Bot User OAuth Token.',
            'not_authed': 'Confira o token configurado.',
            'missing_scope': 'Adicione files:write e reinstale o app no workspace.',
            'not_in_channel': 'Convide o bot para o canal com /invite.',
            'channel_not_found': 'Confira o ID e o acesso do bot ao canal.',
            'token_revoked': 'Gere ou recupere um token válido do app.',
        }
        raise RuntimeError(f'Slack: {codigo}. {dicas.get(codigo, "Verifique as configurações do app.")}') from None
    if not resposta.get('ok') or not resposta.get('files'):
        raise RuntimeError('O Slack não confirmou o envio do arquivo.')
    return resposta['files'][0]['id']


def executar():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--servidor',type=int,default=1,help='id_servidor (padrão: 1)')
    parser.add_argument('--intervalo-python',type=int,default=5,help='segundos entre coletas Python')
    parser.add_argument('--intervalo-java',type=int,default=5,help='segundos entre coletas Java')
    parser.add_argument('--fuso-banco',default='UTC',help='fuso dos DATETIME persistidos')
    parser.add_argument('--fuso-relatorio',default='America/Sao_Paulo',help='fuso de apresentação')
    parser.add_argument('--demo',action='store_true',help='envia ao Slack relatório com dados simulados, sem MySQL')
    args=parser.parse_args()
    if args.servidor<=0 or min(args.intervalo_java,args.intervalo_python)<=0: parser.error('IDs e intervalos devem ser positivos.')
    try:
        from dotenv import load_dotenv
        load_dotenv()
        token, canal = configuracao_slack()
        ZoneInfo(args.fuso_banco); ZoneInfo(args.fuso_relatorio)
        fim=pd.Timestamp(datetime.now(timezone.utc)).floor('s')
        inicio=fim-pd.Timedelta(hours=PERIODO_HORAS)
        servidor, config, dados=(dados_demo if args.demo else consultar_banco)(args,inicio,fim)
        d,series,duplicadas,invalidas=preparar(dados,config,inicio,fim,args)
        eventos=[e for s in series for e in analisar_serie(s,inicio,fim)]
        componentes=analisar_componentes(series,(fim-inicio).total_seconds())
        correl=correlacoes(series)
        nome_arquivo = f"relatorio_{'demo_' if args.demo else ''}servidor_{args.servidor}_{fim.strftime('%Y%m%d_%H%M%S')}.pdf"
        pdf = gerar_pdf(servidor,d,series,eventos,componentes,correl,inicio,fim,args,duplicadas,invalidas)
        id_arquivo = enviar_slack(pdf,nome_arquivo,servidor,inicio,fim,args,token,canal)
        print(f'PDF enviado ao Slack: {nome_arquivo} | canal {canal} | arquivo {id_arquivo}')
    except Exception as erro:
        print(f'Falha ao gerar ou enviar relatório: {erro}',file=sys.stderr)
        return 1
    return 0


if __name__=='__main__':
    raise SystemExit(executar())
