"""Regras tributárias e de custódia usadas nas contas, cada uma com a fonte e a data da conferência.

ATENÇÃO: as fontes abaixo são secundárias (bancos, B3, imprensa de mercado), conferidas em
03/12/2026. A norma oficial não foi lida: reconfirmar antes de depender dos números (ver o plano
da E3, R5). Se uma regra mudar, é aqui (e no teste de fronteira) que se corrige.
"""
from __future__ import annotations

from dataclasses import dataclass

CHECKED_AT = "03/12/2026"

# Renda fixa: IR regressivo sobre o rendimento, pelo tempo da aplicação (dias corridos).
IR_BRACKETS = ((180, 0.225), (360, 0.20), (720, 0.175))
IR_LAST = 0.15

# IOF regressivo (fração do rendimento) nos resgates em menos de 30 dias; dia 30 em diante = 0.
IOF_PCT_BY_DAY = (96, 93, 90, 86, 83, 80, 76, 73, 70, 66, 63, 60, 56, 53, 50, 46, 43, 40, 36, 33,
                  30, 26, 23, 20, 16, 13, 10, 6, 3)

POUPANCA_SELIC_LIMIT = 8.5          # % a.a.: acima, 0,5% a.m. + TR; senão 70% da Selic + TR
POUPANCA_FIXED_MONTHLY = 0.005
POUPANCA_SELIC_FRACTION = 0.70

CUSTODY_B3_AA = 0.0020                       # 0,20% a.a. sobre o Tesouro Direto
CUSTODY_SELIC_EXEMPT_CENTS = 10_000 * 100    # Tesouro Selic: isento até R$ 10 mil (cobra o excedente)

LCI_LCA_MIN_DAYS = 90                        # carência mínima usual das LCI/LCA


@dataclass(frozen=True)
class Rule:
    text: str
    source: str


DESCRIPTIONS = {
    "ir": Rule("IR regressivo sobre o rendimento: 22,5% até 180 dias, 20% até 360, 17,5% até 720,"
               " 15% acima",
               f"Safra, Santander, Itaú (tabela regressiva), conferido em {CHECKED_AT}"),
    "iof": Rule("IOF sobre o rendimento só em resgate antes de 30 dias (96% no dia 1, até 0% no dia 30)",
                f"Safra, Santander, PagBank, conferido em {CHECKED_AT}"),
    "lci_lca": Rule("LCI e LCA: isentas de IR para pessoa física (a MP 1.303/25, que mudaria isso,"
                    " perdeu a validade em 08/10/2025)",
                    f"Lei 11.033/2004 segundo Seu Dinheiro e Tiago Juvêncio; não li a norma, "
                    f"conferido em {CHECKED_AT}"),
    "poupanca": Rule("Poupança (depósitos após 04/05/2012): com Selic meta acima de 8,5% a.a. rende"
                     " 0,5% ao mês + TR; com 8,5% ou menos, 70% da Selic + TR; sem IR e sem IOF",
                     f"Lei 8.177/1991 art. 12 segundo Nubank, Creditas e Serasa, conferido em {CHECKED_AT}"),
    "custodia": Rule("Tesouro Direto: custódia da B3 de 0,20% a.a. (aqui rateada por dia); no Tesouro"
                     " Selic não se cobra até R$ 10 mil e a taxa incide só sobre o excedente",
                     f"B3 e tesourodireto.com.br, conferido em {CHECKED_AT}"),
}
