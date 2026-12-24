"""Lê as datas de um aviso de dividendo da CVM: até que dia ter a ação, quando fica sem direito e quando o dinheiro cai.

É texto livre, então a regra é: na dúvida, não devolve a data. O app mostra o documento de qualquer jeito.
"""
import re
from datetime import date, timedelta

MESES = {m: i + 1 for i, m in enumerate('janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro'.split())}
MESES['marco'] = 3
DATA = re.compile(r'\b(\d{1,2})\s?[ºo°]?\s*(?:de\s+(' + '|'.join(MESES) + r')\s+(?:de\s+)?|[./](\d{1,2})[./])(20\d\d)\b', re.I)
D = r'⟦(\d+)⟧'
MEIO = r'[^⟦⟧.;]'
EXD = r'\bex[\s"“”\'‘’\-–]*(?:direito|divid|juros|jcp|jscp|provento|rendimento|remunera)|["“\'‘]ex["”\'’]'
INICIO = r'(?:a partir d[eo]|desde|do dia|de)(?: o)?(?: dia)?\s*'
# Verbos e palavras que mostram que a data seguinte é de outra coisa (reunião, balanço, aviso anterior).
OUTRA = re.compile(r'aprov|reuni|realizada|assembl|deliber|comunic|divulg|exerc[ií]cio|encerr|findo|declar|anterior|informad|fato relevante|aviso|balanço|comprov|isen[tç]|imun|cadastr|estatuto|\blei\b|publicad|consultad', re.I)
EX = [re.compile(rf'(?:{EXD}){MEIO}{{0,110}}?{INICIO}{D}', re.I), re.compile(rf'(?:a partir d[eo]|desde|\bdo dia|\bde)(?: o)?(?: dia)?\s*{D}{MEIO}{{0,130}}?(?:{EXD})', re.I)]
COM = [
    re.compile(rf'(?:posiç(?:ão|ões) (?:acion|de acionistas|de fechamento|final)|data[\s-]*base|data[\s-]*com\b|data de corte|base acionária|composição acionária)({MEIO}{{0,75}}?){D}', re.I),
    re.compile(rf'(){D}[\s,]*(?:\(?inclusive\)?)?[\s,]*[(“"]*(?:data[\s-]*com\b|data[\s-]*base|data de corte|["“]record date)', re.I),
    re.compile(rf'(?:titulares|detentor[ea]s|inscrit[oa]s|registrad[oa]s|posicionad[oa]s|constarem|proprietári[oa]s)\b({MEIO}{{0,130}}?)\b(?:em|dia|de)\s*{D}', re.I),
]
PAGA = [
    re.compile(rf'(?:pagamentos?|\bpag[oa]s?|creditad[oa]s?)\b({MEIO}{{0,110}}?)\b(em|dia|a partir d[eo]|até|para)(?: o)?(?: próximo)?(?: dia)?:?\s*{D}', re.I),
    re.compile(rf'(?:efetuará|realizará|será realizado|será efetuado|pagará)(,?[^⟦⟧.;]{{0,30}}?)\b(em|dia|a partir d[eo]|até)(?: o)?(?: dia)?\s*{D},?\s*(?:o|a)s?\s+(?:pagamento|dividendo|juros|\w+ parcela)', re.I),
]
NAO_PAGA = re.compile(r'posiç|base|titular|inscrit|direito|\bex\b|negocia|compet[êe]ncia|data de cálculo|relativ|referent', re.I)
# Aviso que muda ou cancela uma data anterior cita as duas: não dá para saber qual vale.
MUDOU = re.compile(r'prorrog|posterg|\balterad[ao] (?:para|de)|remarcad|cancelad[ao]|retifica|suspens[ãa]o do pagamento|republica', re.I)


def _dia(m):
    try:
        return date(int(m[4]), MESES[m[2].lower()] if m[2] else int(m[3]), int(m[1]))
    except ValueError:
        return None


def _tabela(layout):
    """Tabela com uma linha por pagamento: a 1ª data é até quando ter a ação e a última, quando o dinheiro cai."""
    linhas = [x for x in layout.splitlines() if x.strip()]
    datas = [[] if re.search(r'\bAD[RS]s?\b', x) else [d for d in map(_dia, DATA.finditer(x)) if d] for x in linhas]
    boas = [l for l in datas if len(l) >= 2]
    if not boas:
        return []
    # O cabeçalho fica logo acima, às vezes quebrado em várias linhas.
    onde = next(i for i, l in enumerate(datas) if len(l) >= 2)
    cab = re.sub(r'\s+', ' ', ' '.join(linhas[max(0, onde - 6):onde + 1]))
    base = re.search(r'data[\s-]*base|base acionária|data (?:de )?corte|data[\s-]*com\b', cab, re.I)
    if not base or not re.search('pagamento', cab, re.I):
        return []
    tres = [l for l in boas if len(l) == 3 and 1 <= (l[1] - l[0]).days <= 6 and l[1] < l[2]]
    # Base, dia seguinte sem direito e pagamento: o desenho não deixa dúvida. Mesma data-base repetida pode ser outra empresa.
    if tres and re.search(r'\bex\b|ex[\s"”-]*d', cab, re.I) and all(x[0] < y[0] for x, y in zip(tres, tres[1:])):
        return [(l[0], l[2], l[1], False) for l in tres]
    # Banco que paga todo mês: muitas linhas iguais e em ordem.
    if not re.search('pagamento', cab[base.end():], re.I) or len(boas) < 6 or len({len(l) for l in boas}) != 1 or boas != sorted(boas) or any(l != sorted(l) or (l[-1] - l[0]).days > 60 for l in boas):
        return []
    return [(l[0], l[-1], None, False) for l in boas]


def ler(texto, layout, entrega):
    """[(com, paga, ex, ate)]. As datas são date ou None; `ate` = o aviso só diz "até" esse dia. `entrega` = dia do aviso."""
    tab = _tabela(layout)
    if tab:
        return tab
    t = re.split(r'NOTICE TO (?:THE )?(?:SHARE|STOCK)HOLDERS|MATERIAL FACT|NOTICE TO THE MARKET', texto)[0]
    t = re.sub(r'\s+', ' ', t)
    if MUDOU.search(t):
        return []
    t = re.sub(r'(?<=\d)\s+(?=\d de (?:' + '|'.join(MESES) + r'))', '', t)  # "1 8 de maio"
    t = re.sub(r'\b(S\.A|S/A|Av|Ltda|n|nº|art|Sr|Dr|R)\.', r'\1', t)
    dias = []

    def marca(m):
        dias.append(_dia(m))
        return f'⟦{len(dias) - 1}⟧'

    t = DATA.sub(marca, t)
    t = re.sub(r'R\$\s*[\d.,]*\d', 'R$', t)
    # Data da bolsa de Nova York não serve aqui.
    t = re.sub(r'[^.;]*\b(?:titulares|detentores|pagamento)[^.;]*\b(?:ADRs?|ADSs?)\b[^.;]*[.;]', ' ', t) if re.search(r'\bADRs? ', t) and re.search('record date', t, re.I) else t

    ex = {dias[int(m[1])] for r in EX for m in r.finditer(t)}
    com = {dias[int(m[2])] for r in COM for m in r.finditer(t) if not OUTRA.search(m[1]) and not re.search(r'\bpag', m[1], re.I)}
    achados = [(dias[int(m[3])], m[2].lower() == 'até') for r in PAGA for m in r.finditer(t) if not OUTRA.search(m[1]) and not NAO_PAGA.search(m[1])]
    paga = {d: ate for d, ate in achados if d and entrega - timedelta(days=3) <= d <= entrega + timedelta(days=760)}
    perto = lambda s: {d for d in s if d and entrega - timedelta(days=500) <= d <= entrega + timedelta(days=200)}
    com, ex = perto(com) - ex - set(paga), perto(ex)
    paga = {d: a for d, a in paga.items() if d not in ex}
    um = len(com) <= 1 and len(ex) <= 1
    if not um:
        # Mais de um dividendo no mesmo aviso: não dá para saber qual data é de qual. Fica só o que ainda vai acontecer.
        com, ex = {d for d in com if d >= entrega}, {d for d in ex if d >= entrega}
        if len(com) > 1 or len(ex) > 1:
            com, ex = set(), set()
    c, e = next(iter(com), None), next(iter(ex), None)
    if c and e and not 1 <= (e - c).days <= 7:
        # Data de registro depois do dia em que a ação ficou sem direito: comprar até ela não adianta.
        c, e = (None, e) if e <= c else (None, None)
    pagas = [d for d in sorted(paga) if not (c or e) or d > (c or e)]
    if len(pagas) > 4:
        pagas = []
    if not um:
        return [(None, d, None, paga[d]) for d in pagas] + ([(c, None, e, False)] if c or e else [])
    if not pagas:
        return [(c, None, e, False)] if c or e else []
    return [(c, d, e, paga[d]) for d in pagas]


def resumo(texto, layout, entrega):
    """O que vai no arquivo: [até que dia ter a ação, dia do pagamento, 1º dia sem direito], com "~" no "pago até"."""
    iso = lambda d: d.isoformat() if d else ''
    # Sem dia de pagamento, só interessa o que ainda dá tempo de comprar.
    return [[iso(c), ('~' if ate else '') + iso(p), iso(e)] for c, p, e, ate in ler(texto, layout, entrega) if p or (c or e) >= entrega]
