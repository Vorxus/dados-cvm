#!/usr/bin/env python3
"""Coletor da CVM: gera fundamentos.json com balanços e FIIs reais.

Só usa dados abertos da CVM (grátis, sem chave, licença ODbL) e a biblioteca padrão do Python.
Não traz preço: a CVM não publica cotação. O preço entra depois, de outra fonte.
As datas dos dividendos saem do PDF de cada aviso (datas_aviso.py) e precisam do pdftotext (pacote poppler-utils).

Uso: python3 coletor_cvm.py [pasta_de_cache] [arquivo_de_saida]
"""
import csv
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import datas_aviso

BASE = 'https://dados.cvm.gov.br/dados'
SAIDA = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).resolve().parent.parent / 'src' / 'data' / 'fundamentos.json'
HOJE = date.today()
# No começo do ano os arquivos novos ainda não existem ou vêm quase vazios: até abril, olha um ano a mais para trás.
ANO_BASE = (HOJE - timedelta(days=120)).year
RECENTES = range(ANO_BASE - 1, HOJE.year + 1)
ANOS = range(ANO_BASE - 5, HOJE.year + 1)  # o arquivo do ano corrente só existe para exercício fora de dezembro


def baixar(caminho, cache):
    destino = cache / caminho.rsplit('/', 1)[1]
    if not destino.exists():
        print('baixando', destino.name, flush=True)
        try:
            with urllib.request.urlopen(f'{BASE}/{caminho}', timeout=180) as r:
                dados = r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise
        parcial = destino.with_suffix('.parcial')
        parcial.write_bytes(dados)
        parcial.replace(destino)
    return destino


def linhas(zip_, nome):
    if zip_ is None:
        return
    with zipfile.ZipFile(zip_) as z:
        if nome not in z.namelist():
            return
        with z.open(nome) as f:
            yield from csv.DictReader(io.TextIOWrapper(f, 'latin-1'), delimiter=';', quoting=csv.QUOTE_NONE)


def num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return 0.0


CONTAS = {
    'BPA': re.compile(r'^1(\.0[12](\.0[1-4])?)?$'),
    'BPP': re.compile(r'^2(\.\d\d(\.\d\d)?)?$'),
    'DRE': re.compile(r'^3\.(\d\d|11\.01|09\.01|99\.\d\d\.\d\d|99\.\d\d)$'),
    'DVA': re.compile(r'^7\.(04\.01|0[89]\.04\.0[12])$'),
    'DFC_MI': re.compile(r'^6\.0(1|2\.\d\d|3\.\d\d)$'),
    'DFC_MD': re.compile(r'^6\.0(1|2\.\d\d|3\.\d\d)$'),
}


def ler_demonstracoes(zip_, tipo, ano):
    """{cnpj: {(dt_refer, 'U'|'P'): {conta: (descricao, valor)}}}; consolidado vence individual."""
    docs = {}
    for visao in ('ind', 'con'):
        parte = {}
        for doc, padrao in CONTAS.items():
            for r in linhas(zip_, f'{tipo}_cia_aberta_{doc}_{visao}_{ano}.csv'):
                if not padrao.match(r['CD_CONTA']):
                    continue
                ordem = 'P' if r['ORDEM_EXERC'].startswith('PEN') else 'U'
                chave = (r['CNPJ_CIA'], r['DT_REFER'])
                v = int(r['VERSAO'])
                atual = parte.get(chave)
                if atual is None or v > atual['versao']:
                    atual = parte[chave] = {'versao': v, 'U': {}, 'P': {}}
                elif v < atual['versao']:
                    continue
                escala = 1000 if r['ESCALA_MOEDA'].startswith('MIL') else 1
                if r['CD_CONTA'].startswith('3.99'):
                    escala = 1  # lucro por ação já vem em reais
                ini = r.get('DT_INI_EXERC') or ''
                ant = atual[ordem].get(r['CD_CONTA'])
                # O ITR traz o trimestre e o acumulado: fica o que começa antes (acumulado).
                if ant is None or (ini and ini < ant[2]):
                    atual[ordem][r['CD_CONTA']] = (r['DS_CONTA'], num(r['VL_CONTA']) * escala, ini)
        for chave, d in parte.items():
            # Consolidado todo zerado (TIM, por exemplo) não pode vencer o individual.
            if valor(d['U'], '1') and any(v for c, (_, v, _i) in d['U'].items() if c.startswith('3.')):
                docs[chave] = d
    return docs


def valor(d, conta):
    x = d.get(conta)
    return x[1] if x else 0.0


def lucro(d):
    """Lucro dos controladores; se a empresa não separa, o lucro do período."""
    achado = None
    for conta, (desc, v, _) in d.items():
        s = desc.lower()
        if conta in ('3.11.01', '3.09.01') and 'control' in s and 'não control' not in s and v:
            return v
        if conta in ('3.09', '3.11', '3.13') and re.search(r'(lucro|preju|resultado).*per[ií]odo', s) and v:
            achado = v
    return achado


def ebit(d):
    for conta, (desc, v, _) in d.items():
        if conta.startswith('3.0') and 'antes do resultado financeiro' in desc.lower():
            return v
    return None


def patrimonio(d):
    """PL dos controladores (desconta a parte dos minoritários)."""
    total = minoritarios = None
    for conta, (desc, v, _) in d.items():
        s = desc.lower()
        if conta.count('.') == 1 and s.startswith('patrimônio líquido'):
            total = v
            base = conta
    if total is None:
        return None, 0.0
    minoritarios = sum(v for c, (desc, v, _) in d.items() if c.startswith(base + '.') and 'não control' in desc.lower())
    return total - minoritarios, minoritarios


def lpas_declarados(d):
    return [abs(v) for c, (_, v, _i) in d.items() if c.startswith('3.99') and v]


def proventos(d):
    """Dividendos + JCP do exercício (DVA). Quem deixa a DVA zerada: usa o que saiu do caixa (DFC)."""
    dva = sum(valor(d, f'7.0{n}.04.0{k}') for n in (8, 9) for k in (1, 2))
    if dva > 0:
        return dva
    pago = 0.0
    for conta, (desc, v, _) in d.items():
        s = desc.lower()
        if conta.startswith('6.03.') and v < 0 and re.search(r'divid|capital pr[óo]prio|jcp', s) and not re.search(r'n[ãa]o control|minorit|recebid', s):
            pago -= v
    return pago


def caixa_operacional(d):
    x = d.get('6.01')
    return x[1] if x and x[1] else None


def capex(d):
    """O que saiu do caixa para máquinas, prédios, software e concessões (valor positivo)."""
    total = 0.0
    for conta, (desc, v, _) in d.items():
        t = desc.lower()
        if conta.startswith('6.02.') and v < 0 and re.search(r'imobiliz|intang|concess|infraestrutura|ativos? de contrato|propriedades? para invest|capex', t) and not re.search(r'venda|aliena|baixa|receb', t):
            total -= v
    return total


def ajustar_acoes(qtd, candidatos, pl):
    """Algumas empresas informam em milhares. Confere com o lucro por ação declarado;
    sem ele, pelo valor patrimonial por ação (a faixa aceita só uma das duas escalas).
    `candidatos` = [(lucro, [lpas declarados])]. Devolve None quando não dá para confiar."""
    if not qtd:
        return None
    testes = [abs(l) / p for l, ps in candidatos if l for p in ps]
    for escala in (1, 1000):
        if any(0.7 <= t / (qtd * escala) <= 1.4 for t in testes):
            return qtd * escala
    if not testes and pl and pl > 0:
        for escala in (1, 1000):
            if 0.5 <= pl / (qtd * escala) <= 200:
                return qtd * escala
    return None


def limpar_nome(n):
    n = re.sub(r'\s+', ' ', n).strip()
    n = re.sub(r'(?i)\b(responsabilidade limitada|resp\.? ?ltda\.?|de responsabilidade limitada|fundos? de investimentos? imobili[áa]rios?|fdo\.? inv\.? imob\.?|fii|classe [úu]nica)\b', ' ', n)
    n = re.sub(r'(?i)[\s,]+(s\.? ?[/.]?a\.?|rl)(?=\s|$|-)', ' ', n)
    n = re.sub(r'\s+', ' ', n).strip(' -–,.')
    n = re.sub(r"[^\W\d_]+", lambda m: m[0].capitalize(), n)
    return re.sub(r'(?<!^)\b(De|Do|Da|Dos|Das|E|Em|Para)\b', lambda m: m[0].lower(), n)


UTIL = re.compile(r'energia el|saneamento|água', re.I)
FIN = re.compile(r'banco|segur|financ|crédito|arrendamento|previd|bolsas|intermedia', re.I)


# Empresas que preencheram o código de negociação errado no FCA: {cnpj: {ticker: ações por papel}}.
CODIGOS_CORRIGIDOS = {
    '08.902.291/0001-15': {'CMIN3': 1},  # CSN Mineração
    '30.306.294/0001-45': {'BPAC11': 3},  # BTG Pactual: 1 ON + 2 PNA
}


def empresas(cache, avisos_por_cnpj):
    dfps = {}
    for a in ANOS:
        z = baixar(f'CIA_ABERTA/DOC/DFP/DADOS/dfp_cia_aberta_{a}.zip', cache)
        dfps.update(ler_demonstracoes(z, 'dfp', a))
    itrs, capital, pref, ticks = {}, {}, {}, {}
    for a in RECENTES:
        z = baixar(f'CIA_ABERTA/DOC/ITR/DADOS/itr_cia_aberta_{a}.zip', cache)
        itrs.update(ler_demonstracoes(z, 'itr', a))
        zd = cache / f'dfp_cia_aberta_{a}.zip'
        for zz, t in ((z, 'itr'), (zd if zd.exists() else None, 'dfp')):
            for r in linhas(zz, f'{t}_cia_aberta_composicao_capital_{a}.csv'):
                q = num(r['QT_ACAO_TOTAL_CAP_INTEGR']) - num(r['QT_ACAO_TOTAL_TESOURO'])
                k = (r['DT_REFER'], int(r['VERSAO']))
                if q > 0 and k >= capital.get(r['CNPJ_CIA'], (('', 0), 0))[0]:
                    capital[r['CNPJ_CIA']] = (k, q)
                    pref[r['CNPJ_CIA']] = num(r['QT_ACAO_PREF_CAP_INTEGR']) / num(r['QT_ACAO_TOTAL_CAP_INTEGR'])
        zf = baixar(f'CIA_ABERTA/DOC/FCA/DADOS/fca_cia_aberta_{a}.zip', cache)
        novo = defaultdict(dict)
        for r in linhas(zf, f'fca_cia_aberta_valor_mobiliario_{a}.csv'):
            t = r['Codigo_Negociacao'].strip().upper()
            if r['Mercado'] != 'Bolsa' or r.get('Data_Fim_Negociacao') or not re.fullmatch(r'[A-Z][A-Z0-9]{3}(3|4|5|6|11)', t):
                continue
            mult = 1
            if t.endswith('11'):
                mult = sum(int(n) for n in re.findall(r'(\d+)\s*(?:ON|PN|AÇ|AC|ordin|pref|[A-Z]{4}\d)', r['Composicao_BDR_Unit'], re.I))
                if not 2 <= mult <= 20:
                    continue
            novo[r['CNPJ_Companhia']][t] = mult
        ticks.update(novo)
    ticks.update(CODIGOS_CORRIGIDOS)
    setor, nomes = {}, {}
    cad = baixar('CIA_ABERTA/CAD/DADOS/cad_cia_aberta.csv', cache)
    with open(cad, encoding='latin-1') as f:
        for r in csv.DictReader(f, delimiter=';', quoting=csv.QUOTE_NONE):
            if r['SIT'] == 'ATIVO':
                setor[r['CNPJ_CIA']] = r['SETOR_ATIV']
                nomes[r['CNPJ_CIA']] = limpar_nome(r['DENOM_SOCIAL'])

    saida, fora = [], defaultdict(list)
    for cnpj, tk in ticks.items():
        nome1 = next(iter(tk))
        if cnpj not in setor:
            fora['registro inativo'].append(nome1)
            continue
        anuais = sorted((dt, d) for (c, dt), d in dfps.items() if c == cnpj)[-5:]
        if not anuais:
            fora['sem balanço anual'].append(nome1)
            continue
        if anuais[-1][0] < f'{HOJE.year - 2}-12-01':
            fora['balanço velho'].append(nome1)
            continue
        dt_a, ult = anuais[-1]
        tri = sorted((dt, d) for (c, dt), d in itrs.items() if c == cnpj and dt > dt_a)
        dt_b, bal = tri[-1] if tri else anuais[-1]

        def ttm(f):
            a = f(ult['U'])
            if not tri or a is None:
                return a
            u, p = f(bal['U']), f(bal['P'])
            return a if u is None or p is None else a + u - p

        candidatos = [(lucro(d['U']), lpas_declarados(d['U'])) for _, d in reversed(anuais[-2:])]
        if tri:
            candidatos.insert(0, (lucro(bal['U']), lpas_declarados(bal['U'])))
        pl, minor = patrimonio(bal['U'])
        acoes = ajustar_acoes(capital.get(cnpj, (0, 0))[1], candidatos, pl)
        if not acoes:
            fora['quantidade de ações não confere'].append(nome1)
            continue
        lucros = [lucro(d['U']) for _, d in anuais]
        if pl and abs(pl) / acoes > 1000:
            fora['valor por ação absurdo'].append(nome1)
            continue
        if pl is None or any(l is None for l in lucros):
            fora['conta não encontrada'].append(nome1)
            continue
        s = setor[cnpj].replace('Emp. Adm. Part. - ', '').replace('Emp. Adm. Part.-', '').strip() or 'Outros'
        fin = bool(FIN.search(s)) or 'intermedia' in ult['U'].get('3.01', ('',))[0].lower()
        prov = [proventos(d['U']) for _, d in anuais]
        l12 = ttm(lucro)
        base = {
            'nome': nomes[cnpj],
            'setor': s,
            'atualizadoEm': dt_b,
            'anosComProvento': sum(1 for x in prov if x > 0),
        }
        if fin:
            base['financeira'] = True
        if UTIL.search(s):
            base['utilidade'] = True
        if pl > 0 and l12 is not None:
            base['roe'] = round(l12 / pl, 4)
        rec = ttm(lambda d: valor(d, '3.01'))
        if rec and rec > 0 and l12 is not None and not fin:
            base['margemLiquida'] = round(l12 / rec, 4)
        if not fin:
            b = bal['U']
            e = ttm(ebit)
            caixa = valor(b, '1.01.01') + valor(b, '1.01.02')
            divida = valor(b, '2.01.04') + valor(b, '2.02.01')
            if e is not None:
                base['ebit'] = round(e)
                ebitda = e + abs(ttm(lambda d: valor(d, '7.04.01')) or 0)
                if ebitda > 0:
                    base['dividaLiquidaEbitda'] = round((divida - caixa) / ebitda, 2)
            giro = (valor(b, '1.01') - caixa) - (valor(b, '2.01') - valor(b, '2.01.04'))
            tang = max(0, giro) + valor(b, '1.02.03')
            if tang > 0:
                base['capitalTangivel'] = round(tang)
            base['dividaLiquida'] = round(divida - caixa + minor)
            # Lucro que vira caixa: 3 anos somados, para um ano fora da curva não enganar.
            fcos = [caixa_operacional(d['U']) for _, d in anuais[-3:]]
            if len(fcos) == 3 and None not in fcos and sum(lucros[-3:]) > 0:
                base['caixaSobreLucro'] = round(sum(fcos) / sum(lucros[-3:]), 2)
            depreciacao = abs(ttm(lambda d: valor(d, '7.04.01')) or 0)
            gasto = ttm(capex)
            # Lucro do dono (Buffett, carta de 1986), com todo o investimento no lugar do de manutenção.
            # Investimento muito menor que a depreciação: a compra está em outra linha (locadora de carros), e a conta enganaria.
            if l12 is not None and gasto and depreciacao and gasto >= 0.5 * depreciacao:
                base['lucroDoDono'] = round(l12 + depreciacao - gasto)
        # Papel principal: unit, depois PN (se as PN pesam no capital), depois ON.
        fila = ('11', '4', '3', '5', '6') if pref.get(cnpj, 0) >= 0.25 else ('11', '3', '4', '5', '6')
        ordem = sorted(tk, key=lambda t: fila.index(t[4:]))
        for t in ordem:
            m = tk[t]
            saida.append({
                'ticker': t,
                **base,
                **({} if t == ordem[0] else {'secundaria': True}),
                'acoes': round(acoes / m),
                'lpaAnos': [round(l / acoes * m, 4) for l in lucros],
                'vpa': round(pl / acoes * m, 4),
                'dpa12m': round(prov[-1] / acoes * m, 4),
                **({'avisos': avisos_por_cnpj[cnpj]} if avisos_por_cnpj.get(cnpj) else {}),
            })
    return sorted(saida, key=lambda e: e['ticker']), fora


def trimestral(cache):
    """Informe trimestral: vacância, contratos, inquilinos e rendimento declarado, por CNPJ do fundo."""
    declarado, ultimo, tab = defaultdict(dict), {}, {'imovel': defaultdict(list), 'imovel_renda_acabado_inquilino': defaultdict(list), 'complemento': defaultdict(list)}
    for a in RECENTES:
        z = baixar(f'FII/DOC/INF_TRIMESTRAL/DADOS/inf_trimestral_fii_{a}.zip', cache)
        cotas = {}
        for r in linhas(z, f'inf_trimestral_fii_geral_{a}.csv'):
            c, k = r['CNPJ_Fundo_Classe'], (r['Data_Referencia'], int(r['Versao']))
            cotas[(c, *k)] = num(r['Quantidade_Cotas_Emitidas'])
            ultimo[c] = max(ultimo.get(c, k), k)
        for r in linhas(z, f'inf_trimestral_fii_resultado_contabil_financeiro_{a}.csv'):
            c, dt, v = r['CNPJ_Fundo_Classe'], r['Data_Referencia'], int(r['Versao'])
            q = cotas.get((c, dt, v))
            if q and v >= declarado[c].get(dt, (0,))[0]:
                declarado[c][dt] = (v, num(r['Rendimentos_Declarados']) / q)
        for nome, d in tab.items():
            for r in linhas(z, f'inf_trimestral_fii_{nome}_{a}.csv'):
                d[(r['CNPJ_Fundo_Classe'], r['Data_Referencia'], int(r['Versao']))].append(r)
    saida = {}
    for c, k in ultimo.items():
        if k[0] < (HOJE - timedelta(days=380)).isoformat():
            continue
        item = {}
        imoveis = [r for r in tab['imovel'][(c, *k)] if r['Classe'] == 'Imóveis para renda acabados']
        area = sum(num(r['Area']) for r in imoveis)
        # Imóvel "100% vago" que dá receita: o fundo trocou vacância por ocupação. Aí não dá para usar nada.
        trocado = any(num(r['Percentual_Vacancia']) > 0.98 and num(r['Percentual_Receitas_FII']) > 0 for r in imoveis)
        receita = sum(num(r['Percentual_Receitas_FII']) for r in imoveis)
        # Tudo zerado, sem receita por imóvel, é campo que não foi preenchido.
        if area > 0 and not trocado and (receita > 0.2 or any(num(r['Percentual_Vacancia']) for r in imoveis)):
            item['vacancia'] = round(sum(num(r['Area']) * num(r['Percentual_Vacancia']) for r in imoveis) / area, 4)
        inq = [num(r['Percentual_Receitas_FII']) for r in tab['imovel_renda_acabado_inquilino'][(c, *k)]]
        if 0.4 <= sum(inq) <= 1.05:
            item['maiorInquilino'] = round(max(inq), 4)
        for r in tab['complemento'][(c, *k)]:
            p = 'Percentual_Vencimento_Receita_FII_Faixa_'
            faixa = {n[len(p):]: num(v) for n, v in r.items() if n.startswith(p)}
            soma = sum(faixa.values())
            if 0.4 <= soma <= 1.05:
                item['vence12m'] = round(sum(faixa[f] for f in ('Ate_3Meses', '3a6Meses', '6a9Meses', '9a12Meses')) / soma, 4)
                item['vence36m'] = round((soma - faixa['Acima_36Meses'] - faixa['Indeterminado']) / soma, 4)
        if item:
            item['trimestre'] = k[0][:7]
        # No 2º e no 4º trimestre o declarado é o do semestre inteiro.
        d = {dt: v for dt, (_, v) in declarado[c].items()}
        a = int(k[0][:4])
        fim = k[0][5:]
        g = lambda ano, m: d.get(f'{ano}-{m}')
        partes = {
            '12-31': [g(a, '06-30'), g(a, '12-31')],
            '06-30': [g(a - 1, '12-31'), g(a, '06-30')],
            '03-31': [g(a, '03-31'), g(a - 1, '12-31'), g(a - 1, '06-30'), g(a - 1, '03-31')],
            '09-30': [g(a, '09-30'), g(a, '06-30'), g(a - 1, '12-31'), g(a - 1, '09-30')],
        }.get(fim, [None])
        if all(x is not None and x > 0 for x in partes):
            item['_declarado'] = sum(partes) if len(partes) == 2 else sum(partes[:3]) - partes[3]
        saida[c] = item
    return saida


def fiis(cache):
    tri = trimestral(cache)
    geral, comp, ativo = {}, defaultdict(dict), {}
    for a in RECENTES:
        z = baixar(f'FII/DOC/INF_MENSAL/DADOS/inf_mensal_fii_{a}.zip', cache)
        for r in linhas(z, f'inf_mensal_fii_geral_{a}.csv'):
            k = (r['Data_Referencia'], int(r['Versao']))
            c = r['CNPJ_Fundo_Classe']
            if k >= geral.get(c, (('', 0), 0))[0]:
                geral[c] = (k, r)
        for r in linhas(z, f'inf_mensal_fii_complemento_{a}.csv'):
            m = comp[r['CNPJ_Fundo_Classe']]
            d, v = r['Data_Referencia'], int(r['Versao'])
            if d not in m or v >= m[d][0]:
                m[d] = (v, r)
        for r in linhas(z, f'inf_mensal_fii_ativo_passivo_{a}.csv'):
            k = (r['Data_Referencia'], int(r['Versao']))
            c = r['CNPJ_Fundo_Classe']
            if k >= ativo.get(c, (('', 0), 0))[0]:
                ativo[c] = (k, r)
    ultimo = max(d for m in comp.values() for d in m)
    saida, fora = {}, defaultdict(list)
    for c, (_, g) in geral.items():
        isin = re.fullmatch(r'BR([A-Z0-9]{4})CTF\d{3}', g['Codigo_ISIN'].strip().upper())
        if not isin or g['Mercado_Negociacao_Bolsa'] != 'S' or g['Fundo_Exclusivo'] == 'S':
            continue
        t = isin[1] + '11'
        meses = sorted(comp[c])[-12:]
        if len(meses) < 12:
            fora['menos de 12 meses'].append(t)
            continue
        r = comp[c][meses[-1]][1]
        cotistas = int(num(r['Total_Numero_Cotistas']))
        if cotistas < 500 or int(meses[-1][:4]) * 12 + int(meses[-1][5:7]) < int(ultimo[:4]) * 12 + int(ultimo[5:7]) - 2:
            fora['poucos cotistas ou parado'].append(t)
            continue
        vp = num(r['Valor_Patrimonial_Cotas'])
        dys = [num(comp[c][m][1]['Percentual_Dividend_Yield_Mes']) for m in meses]
        # O campo é fração (0,01 = 1%). Acima de 5% num mês é erro de digitação ou venda de imóvel.
        if vp <= 0:
            fora['cota sem valor'].append(t)
            continue
        # Zero quase sempre é campo não preenchido: melhor dizer que não sabe do que mostrar 0%.
        dy_ok = max(dys) <= 0.05 and min(dys) >= 0 and sum(d > 0 for d in dys) >= 11 and sum(dys) >= 0.03
        rendimento = sum(dys) * vp if dy_ok else None
        extra = tri.get(c, {})
        decl = extra.pop('_declarado', None)
        if dy_ok and decl:
            fora['conferência: declarado / mensal'].append(f'{decl / rendimento:.2f}')
        if not dy_ok and decl and 0.03 <= decl / vp <= 0.2:
            # Sem o mensal, vale o declarado no informe trimestral.
            rendimento = decl
            extra['rendimentoAproximado'] = True
        if rendimento is None:
            fora['sem rendimento: informe fora do normal (fica na lista)'].append(t)
        a = ativo.get(c, (0, {}))[1]
        total = num(a.get('Total_Investido'))
        papel = sum(num(a.get(k)) for k in ('CRI', 'CRI_CRA', 'LCI', 'LCI_LCA', 'LIG', 'Letras_Hipotecarias'))
        seg = g['Segmento_Atuacao'].strip() or 'Outros'
        if total > 0 and papel / total > 0.5:
            seg = 'Papel'
        elif total > 0 and num(a.get('FII')) / total > 0.5:
            seg = 'Fundo de fundos'
        item = {
            'ticker': t,
            'nome': limpar_nome(g['Nome_Fundo_Classe']) or t,
            'segmento': seg,
            'vpCota': round(vp, 4),
            **({'rendimento12m': round(rendimento, 4)} if rendimento else {}),
            **extra,
            'cotistas': cotistas,
            'atualizadoEm': meses[-1][:7],
        }
        if t not in saida or saida[t]['cotistas'] < cotistas:
            saida[t] = item
    return sorted(saida.values(), key=lambda f: f['ticker']), fora


# CNPJ de cada ETF da lista curta.
ETFS = {
    '10406511000161': 'BOVA11', '21407758000119': 'BOVV11', '10406600000108': 'SMAL11', '13416245000146': 'DIVO11',
    '19909560000191': 'IVVB11', '17036289000100': 'SPXI11', '35578672000163': 'NASD11', '42280262000105': 'WRLD11',
    '45823821000166': 'LFTS11', '38354864000184': 'B5P211', '31024153000100': 'IMAB11',
}


def etfs(cache):
    """Patrimônio de cada ETF, em reais, pelo cadastro de fundos."""
    z = baixar('FI/CAD/DADOS/registro_fundo_classe.zip', cache)
    r = {}
    for x in linhas(z, 'registro_classe.csv'):
        t = ETFS.get(x['CNPJ_Classe'].zfill(14))
        if t and num(x['Patrimonio_Liquido']) > 0:
            r[t] = round(num(x['Patrimonio_Liquido']))
    return r


AVISO = re.compile(r'dividendo|juros sobre (o )?capital|\bjcp\b|provento|remuneração a(os)? acionistas', re.I)
# Documento sobre dividendo que não traz valor nem data para o acionista comum.
FORA_DO_AVISO = re.compile(r'não residente|pol[ií]tica de|esclareciment|aumento d[eo] capital|questionamento|oficio|ofício', re.I)


def avisos(cache):
    """Os 2 últimos avisos de dividendo de cada empresa: data, título e número do documento."""
    todos = defaultdict(dict)
    for a in RECENTES:
        z = baixar(f'CIA_ABERTA/DOC/IPE/DADOS/ipe_cia_aberta_{a}.zip', cache)
        for r in linhas(z, f'ipe_cia_aberta_{a}.csv'):
            if r['Categoria'] not in ('Aviso aos Acionistas', 'Fato Relevante', 'Comunicado ao Mercado'):
                continue
            # "||" separa assuntos: fica só o que fala de dividendo.
            t = next((x.strip() for x in (r['Assunto'] or '').split('||') if AVISO.search(x) and not FORA_DO_AVISO.search(x)), None)
            doc = [re.search(rf'{k}=(\d+)', r['Link_Download'] or '') for k in ('numProtocolo', 'numSequencia', 'numVersao')]
            if not t or not all(doc):
                continue
            # Aviso aos acionistas traz as datas: no mesmo dia, ele ganha do fato relevante.
            nota = r['Categoria'] == 'Aviso aos Acionistas'
            dia = r['Data_Entrega']
            if dia not in todos[r['CNPJ_Companhia']] or nota:
                todos[r['CNPJ_Companhia']][dia] = [dia, t if len(t) <= 110 else t[:109] + '…', '.'.join(d.group(1) for d in doc)]
    return {c: [v for _, v in sorted(d.items(), reverse=True)[:2]] for c, d in todos.items()}


DOCUMENTO = 'https://www.rad.cvm.gov.br/ENET/frmDownloadDocumento.aspx?Tela=ext&descTipo=IPE&CodigoInstituicao=1&numProtocolo={}&numSequencia={}&numVersao={}'
LEITOR = 1  # mude quando melhorar o datas_aviso.py: faz ler de novo todos os avisos


def datas_dos_avisos(emp, cache):
    """Põe as datas em cada aviso (4º item). Só baixa o documento que ainda não foi lido."""
    antes = json.loads(SAIDA.read_text(encoding='utf-8')) if SAIDA.exists() else {}
    lidos = {a[2]: a[3] for e in antes.get('empresas', []) for a in e.get('avisos', []) if len(a) > 3} if antes.get('leitor') == LEITOR else {}
    limite = (HOJE - timedelta(days=366)).isoformat()
    todos = {a[2]: a for e in emp for a in e.get('avisos', []) if a[0] >= limite}

    def ler(a):
        if a[2] in lidos:
            return lidos[a[2]]
        try:
            pdf = cache / f'aviso-{a[2]}.pdf'
            if not pdf.exists():
                with urllib.request.urlopen(DOCUMENTO.format(*a[2].split('.')), timeout=60) as r:
                    pdf.write_bytes(r.read(20_000_000))
            texto = lambda *op: subprocess.run(['pdftotext', *op, str(pdf), '-'], capture_output=True, timeout=30, check=True).stdout.decode('utf-8', 'ignore')
            return datas_aviso.resumo(texto(), texto('-layout'), date.fromisoformat(a[0]))
        except (OSError, ValueError, subprocess.SubprocessError):
            return None  # tenta de novo amanhã

    if not shutil.which('pdftotext'):
        print('sem pdftotext: avisos ficam sem as datas novas')
        achados = {k: lidos.get(k) for k in todos}
    else:
        with ThreadPoolExecutor(4) as fila:
            achados = dict(zip(todos, fila.map(ler, todos.values())))
    for e in emp:
        if 'avisos' in e:
            e['avisos'] = [[*a[:3], achados[a[2]]] if achados.get(a[2]) is not None else a[:3] for a in e['avisos']]
    print(f'avisos: {len(todos)}, novos {sum(k not in lidos for k in todos)}, com data {sum(bool(v) for v in achados.values())}, sem leitura {sum(v is None for v in achados.values())}')


TESOURO = ('https://www.tesourotransparente.gov.br/ckan/dataset/df56aa42-484a-4a59-8184-7676580c81e3/resource/'
           '796d2059-14e9-44e3-80c9-2d9e30b405c1/download/precotaxatesourodireto.csv')


def tesouro(cache):
    """Taxas de compra do Tesouro Direto no último dia, e se o IPCA+ paga mais ou menos que no passado."""
    destino = cache / 'tesouro.csv'
    if not destino.exists():
        with urllib.request.urlopen(TESOURO, timeout=120) as r:
            destino.write_bytes(r.read())
    dia = lambda s: date(int(s[6:]), int(s[3:5]), int(s[:2]))
    por_dia = defaultdict(list)
    ultimos = {}
    for l in destino.read_text(encoding='latin1').splitlines()[1:]:
        nome, vence, base, taxa = l.split(';')[:4]
        if nome not in ('Tesouro Selic', 'Tesouro Prefixado', 'Tesouro IPCA+') or not taxa:
            continue
        v, b, t = dia(vence), dia(base), float(taxa.replace(',', '.'))
        ultimos.setdefault(b, []).append((nome, v, t))
        # Prazo parecido em todas as datas, para comparar igual com igual.
        if nome == 'Tesouro IPCA+' and b.year >= 2010 and 5 <= (v - b).days / 365 <= 12:
            por_dia[b].append(t)
    hoje = max(ultimos)
    if (HOJE - hoje).days > 10:
        raise ValueError(f'taxas velhas: {hoje}')
    titulos = []
    for nome, menos, mais in (('Tesouro Selic', 1, 99), ('Tesouro Prefixado', 1.5, 99), ('Tesouro IPCA+', 2, 99)):
        do_tipo = sorted((v, t) for n, v, t in ultimos[hoje] if n == nome and menos <= (v - hoje).days / 365 <= mais)
        titulos += [{'nome': nome, 'vence': v.isoformat(), 'taxa': t} for v, t in do_tipo[:3]]
    r = {'data': hoje.isoformat(), 'titulos': titulos}
    medias = {d: sum(x) / len(x) for d, x in por_dia.items()}
    if hoje in medias and len(medias) > 1000:
        r['ipcaMaiorQue'] = round(sum(x < medias[hoje] for x in medias.values()) / len(medias), 2)
    return r


def main():
    cache = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix='cvm-'))
    cache.mkdir(parents=True, exist_ok=True)
    emp, f1 = empresas(cache, avisos(cache))
    fundos_indice = etfs(cache)
    fundos, f2 = fiis(cache)
    try:
        titulos = tesouro(cache)
    except (OSError, ValueError) as e:
        # Site fora do ar: os balanços continuam valendo.
        print('sem taxas do Tesouro:', e)
        titulos = json.loads(SAIDA.read_text(encoding='utf-8')).get('tesouro') if SAIDA.exists() else None
    for rot, f in (('empresas', f1), ('fiis', f2)):
        for motivo, ts in f.items():
            print(f'fora ({rot}) {motivo}: {len(ts)}', ' '.join(sorted(ts)[:25] if 'confer' not in motivo else sorted(ts)[::max(1, len(ts) // 20)]))
    datas_dos_avisos(emp, cache)
    if len(emp) < 200 or len(fundos) < 100:
        sys.exit(f'Poucos dados ({len(emp)} ações, {len(fundos)} FIIs): não gravei nada.')
    if SAIDA.exists():
        antes = json.loads(SAIDA.read_text(encoding='utf-8'))
        if len(emp) < 0.9 * len(antes['empresas']) or len(fundos) < 0.9 * len(antes['fiis']):
            sys.exit(f"Caiu demais (antes {len(antes['empresas'])} ações e {len(antes['fiis'])} FIIs, agora {len(emp)} e {len(fundos)}): mantive o arquivo antigo.")
    SAIDA.write_text(json.dumps({'atualizadoEm': HOJE.isoformat(), 'fonte': 'CVM dados abertos', 'leitor': LEITOR, 'empresas': emp, 'fiis': fundos, 'etfs': fundos_indice, **({'tesouro': titulos} if titulos else {})}, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')
    print(f'{len(emp)} ações e {len(fundos)} FIIs, {len(fundos_indice)} ETFs em {SAIDA} ({SAIDA.stat().st_size // 1024} KB)')


if __name__ == '__main__':
    main()
