"""Rode: python3 scripts/teste_datas_aviso.py"""
from datetime import date

from datas_aviso import resumo

DIA = date(2026, 12, 15)


def caso(texto, espera, layout='', dia=DIA):
    r = resumo(texto, layout, dia)
    assert r == espera, f'{r} != {espera}\n{texto}'


# Aviso comum, com tudo.
caso('aprovou juros aos titulares de ações escriturais em 18 de dezembro de 2026. De 21 de dezembro de 2026 em diante, as ações serão negociadas “ex-juros sobre capital próprio”. '
     'O pagamento de JCP está previsto para ocorrer em 10 de março de 2027.', [['2026-12-18', '2027-03-10', '2026-12-21']])
# "Até" não é data certa.
caso('com base na posição acionária do dia 23/12/2026. O pagamento será realizado até 29/01/2027.', [['2026-12-23', '~2027-01-29', '']])
# O dia do pagamento nunca vira dia de comprar.
caso('comunica aos acionistas inscritos que efetuará, em 28 de dezembro de 2026, o pagamento da parcela dos dividendos.', [['', '2026-12-28', '']])
# Mudou de data: cita as duas, então não mostra nenhuma.
caso('O pagamento, previsto para 24 de dezembro de 2026, foi alterado e prorrogado para o dia 28 de dezembro de 2026.', [])
# Dois dividendos, duas datas-base: não junta com o pagamento errado.
caso('Dividendo A com base na posição acionária de 18/12/2026. Dividendo B com base na posição acionária de 29/12/2026. Serão pagos em 10/03/2027.', [['', '2027-03-10', '']])
# Data de reunião, balanço e isenção não conta.
caso('Aprovado em reunião realizada em 10 de dezembro de 2026, com balanço de 30 de setembro de 2026. Comprovar isenção até 20 de dezembro de 2026.', [])
# Data de registro depois do dia "ex": comprar até ela não adianta.
caso('data-base de 23/12/2026. As ações serão negociadas ex-dividendos a partir de 22/12/2026. Os dividendos serão pagos em 10/03/2027.', [['', '2027-03-10', '2026-12-22']])
# Tabela de parcelas e tabela mensal de banco.
caso('', [['2026-12-18', '2027-01-05', '2026-12-21'], ['2027-01-21', '2027-02-02', '2027-01-22']],
     'Evento Data Corte Data ex Data de pagamento\n1ª 18/12/2026 21/12/2026 05/01/2027 R$ 0,29\n2ª 21/01/2027 22/01/2027 02/02/2027 R$ 0,29')
caso('', [['2027-02-01', '2027-03-01', '2027-02-02']], 'data-base de Direito Data “Ex-Direito” Data de Pagamento\nFevereiro 1o.2.2027 2.2.2027 1o.3.2027')
# Duas empresas na mesma tabela: não dá para saber de quem é.
caso('', [], 'Data-Base Data Ex-Direito Data de Pagamento\nA 16/12/2026 17/12/2026 05/01/2027\nB 16/12/2026 17/12/2026 06/01/2027')
print('ok')
