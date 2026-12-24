# dados-cvm

Dados públicos de investimentos do Brasil em um arquivo só.

`fundamentos.json` junta balanços de empresas da bolsa e informes de fundos imobiliários (FIIs), avisos de dividendos e
tamanho de alguns ETFs, a partir dos [dados abertos da CVM](https://dados.cvm.gov.br), e as taxas do Tesouro Direto, do
[Tesouro Transparente](https://www.tesourotransparente.gov.br). Atualiza sozinho de segunda a sexta.

- Não tem preço, carteira nem dado de pessoa.
- Pode ter erro. É material de estudo, não recomendação de investimento.
- As datas dos dividendos são lidas do PDF de cada aviso (`datas_aviso.py`). Na dúvida, o programa não põe a data. Confira sempre no documento.
- Para gerar à mão (precisa do `pdftotext`): `python3 coletor_cvm.py pasta_de_cache fundamentos.json`

Fontes: Comissão de Valores Mobiliários (CVM) e Tesouro Nacional. O arquivo é um banco de dados derivado e segue a mesma licença,
[ODbL](https://opendatacommons.org/licenses/odbl/1-0/).
