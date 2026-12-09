from __future__ import annotations

import argparse
from pathlib import Path
from typing import List

import pandas as pd
import toml

import dash
from dash import dcc, html, dash_table
import plotly.express as px

from sqlalchemy import create_engine

from credit_simulation.src import analysis_risk_module2 as analysis
from credit_simulation.src import ncl


def load_config(path: Path) -> dict:
    """Загрузить TOML‑конфигурацию.

    Args:
      path: Путь к файлу TOML.

    Returns:
      Словарь с параметрами конфигурации.
    """
    return toml.load(path)


def load_portfolio(conn_str: str) -> tuple[pd.DataFrame, ...]:
    """Загрузить данные портфеля для дашборда.

    Все риск-метрики берутся из модуля аналитики (единые определения, спека
    ``risk-dashboard``); здесь только переименование колонок под графики.

    Returns:
      Кортеж датафреймов: (facts, bucket, cure, default, pay, vint, par, stage, roll, iss, iss_q).
    """
    facts = analysis.load_facts(conn_str)
    issues = analysis.load_issues(conn_str)
    if facts.empty:
        empty = pd.DataFrame()
        return empty, empty, empty, empty, empty, empty, empty, empty, empty, empty, empty

    m = analysis.compute_all(facts, issues)

    def pm(df: pd.DataFrame) -> pd.DataFrame:
        return df.rename(columns={"period_month": "pm"})

    vint = m["vintage_pd_12m"].rename(columns={"cohort_month": "cohort"})

    # Выдачи помесячно и поквартально
    issues = issues.copy()
    issues["pm"] = issues["cohort_month"].dt.to_period("M").dt.to_timestamp()
    iss = issues.groupby("pm").agg(
        loans_cnt=("loan_id", "count"),
        amount_sum=("loan_amount", "sum"),
        amount_avg=("loan_amount", "mean"),
        rate_avg=("interest_rate", "mean"),
        term_avg=("term_months", "mean"),
    ).reset_index()
    iss_q = iss.copy()
    iss_q["q"] = pd.to_datetime(iss_q["pm"]).dt.to_period("Q").dt.to_timestamp()
    iss_q = iss_q.groupby("q").agg(
        loans_cnt=("loans_cnt", "sum"),
        amount_sum=("amount_sum", "sum"),
        amount_avg=("amount_avg", "mean"),
        rate_avg=("rate_avg", "mean"),
        term_avg=("term_avg", "mean"),
    ).reset_index()

    return (
        pm(facts), pm(m["bucket_distribution"]), pm(m["cure_rates"]), pm(m["default_rates"]),
        pm(m["payment_ratios"]), vint, pm(m["par"]), pm(m["stage_mix"]), pm(m["roll_rates"]), iss, iss_q,
    )


def build_ncl_tab(conn_str: str, start: str = "2010-01", end: str = "2015-12") -> list:
    """Содержимое вкладки NCL: таблицы модуля 3 из базы, а если их нет — расчёт на лету."""
    engine = create_engine(conn_str, future=True)
    res = ncl.load_results(engine)
    source = "таблицы ncl_* в базе"
    if res is None:
        df = ncl.load_facts(engine)
        if df.empty:
            return [html.P("Нет данных факта. Запустите модули 1 и 2.")]
        res = ncl.run_ncl(df, start, end)
        source = "расчёт при старте дашборда (модуль NCL не запускался)"
    monthly, annual, p = res["monthly"], res["annual"], res["parameters"]
    s_ts, e_ts = pd.Timestamp(f"{start}-01"), pd.Timestamp(f"{end}-01")
    monthly = monthly[monthly["period_month"].between(s_ts, e_ts)]
    annual = annual[annual["year"].between(s_ts.year, e_ts.year)]

    fig_res = px.line(monthly, x="period_month", y=["gross", "reserve"],
                      title="NCL: валовый портфель и резерв ECL")
    fig_cor = px.line(monthly, x="period_month", y="cor_annualized",
                      title="NCL: Cost of Risk помесячно (годовое выражение)")
    fig_cor.update_yaxes(tickformat=".1%")

    pct_cols = ["cor", "ncl_rate", "coverage_end", "stage3_share_end", "stage3_coverage_end"]
    ann = annual[["year", *pct_cols, "new_defaults"]].copy()
    for c in pct_cols:
        ann[c] = (ann[c] * 100).round(2)
    ann["new_defaults"] = ann["new_defaults"].astype(int)
    names = {"year": "Год", "cor": "CoR, %", "ncl_rate": "NCL rate, %", "coverage_end": "Покрытие на конец, %",
             "stage3_share_end": "Доля Stage 3, %", "stage3_coverage_end": "Покрытие Stage 3, %",
             "new_defaults": "Новых дефолтов"}
    annual_table = dash_table.DataTable(
        columns=[{"name": names[c], "id": c} for c in ann.columns], data=ann.to_dict("records"),
        style_cell={"textAlign": "right"}, style_table={"marginBottom": "16px"},
    )
    param_table = dash_table.DataTable(
        columns=[{"name": "Бакет", "id": "bucket"}, {"name": "PD12, %", "id": "pd12"},
                 {"name": "PD lifetime, %", "id": "pdl"}, {"name": "Коэф. EAD 12 мес.", "id": "f12"},
                 {"name": "Коэф. EAD lifetime", "id": "fl"}, {"name": "Наблюдений", "id": "n"}],
        data=param_rows(p), style_cell={"textAlign": "right"},
    )
    return [
        html.P("Модуль 3: резерв ECL по стадиям IFRS9 (прокси), Cost of Risk = (Δрезерва + списания) / "
               "средний портфель, NCL rate = списания / средний портфель. Методология — спека ncl-cost-of-risk."),
        html.Small(f"Источник: {source}."),
        html.H4("Годовые показатели"), annual_table,
        dcc.Graph(figure=fig_res), dcc.Graph(figure=fig_cor),
        html.H4(f"Параметры риска (окно {p.window_start} – {p.window_end})"),
        html.P(f"LGD = {p.lgd:.1%} по {p.defaults_for_lgd} закрытым дефолтам; "
               f"кривая взыскания — {len(p.recovery_curve)} мес.; "
               f"ECL {'дисконтирован по ставке кредита' if p.discounted else 'без дисконтирования'}."),
        html.P(lgd_text(p)),
        html.P(forward_looking_text(p)),
        param_table,
    ]


def param_rows(p: ncl.RiskParameters) -> list:
    """Строки таблицы параметров: PD и коэффициенты EAD по бакетам (аудит У5)."""
    return [{"bucket": b, "pd12": round(p.pd12[b] * 100, 2), "pdl": round(p.pd_lifetime[b] * 100, 2),
             "f12": round(p.ead_factor12.get(b, 1.0), 3), "fl": round(p.ead_factor_lifetime.get(b, 1.0), 3),
             "n": p.pd_observations[b]} for b in ncl.PERFORMING_BUCKETS]


def lgd_text(p: ncl.RiskParameters) -> str:
    """LGD по году дефолта (в скобках — число дефолтов с завершённым взысканием)."""
    if not p.lgd_by_year:
        return "LGD по году дефолта не оценён."
    years = ", ".join(f"{y}: {v:.1%} ({p.lgd_by_year_obs.get(y, 0)})" for y, v in sorted(p.lgd_by_year.items()))
    return (f"LGD по году дефолта: {years}. В ECL входит LGD окна; коэффициент EAD — EAD при дефолте / "
            f"EAD строки (погашение до дефолта).")


def forward_looking_text(p: ncl.RiskParameters) -> str:
    """Описание прогнозной поправки PD для вкладки NCL."""
    fl = p.forward_looking
    if not fl:
        return "PD через цикл (TTC), без макросценариев."
    sc = ", ".join(f"{s['name']} {s['weight']:.0%} ({s['rate_cbr_shift']:+g} п.п.)" for s in fl["scenarios"])
    shrink = ""
    if fl.get("beta_prior_sd") is not None and "beta_raw" in fl:
        shrink = (f" (оценка {fl['beta_raw']:.3f} ± {fl.get('beta_se', 0.0):.3f}, сжата к "
                  f"{fl.get('beta_prior_mean', 0.0):g} с τ = {fl['beta_prior_sd']:g})")
    clip = ""
    if fl.get("z_min") is not None and fl.get("z_max") is not None:
        clip = f"; ставка сценария ограничена диапазоном окна оценки {fl['z_min']:.2f}–{fl['z_max']:.2f}"
    lgd = (f" LGD — по дефолтам последних {fl['lgd_recent_months']} мес. на месяц расчёта."
           if fl.get("lgd_recent_months") else " LGD — по окну оценки (TTC).")
    return (f"PD с прогнозной поправкой: β = {fl['beta']:.3f}{shrink} на 1 п.п. ставки ЦБ, z̄ = {fl['z_mean']:.2f}{clip}; "
            f"сценарии: {sc}.{lgd}")


def build_app(conn: str, cfg_path: Path) -> dash.Dash:
    """Собрать Dash‑приложение (read‑only) с вкладками и таблицами.

    Args:
      conn: Строка подключения к БД.
      cfg_path: Путь к файлу конфигурации TOML.

    Returns:
      Инициализированное приложение Dash.
    """
    cfg = load_config(cfg_path)
    facts, bucket, cure, default, pay, vint, par, stage, roll, iss, iss_q = load_portfolio(conn)

    app = dash.Dash(__name__)
    app.title = "Risk Dashboard (Read-only)"

    # Config as table with descriptions
    desc = cfg.get("descriptions", {})
    cfg_rows = []
    for section_name in ["simulation","loan_parameters","sensitivity","database","collections"]:
        if section_name in cfg:
            for k, v in cfg[section_name].items():
                dsc = desc.get(section_name, {}).get(k, "")
                cfg_rows.append({
                    "section": section_name,
                    "parameter": k,
                    "value": str(v),
                    "description": dsc,
                })
    cfg_table = dash_table.DataTable(
        columns=[
            {"name": "Section", "id": "section"},
            {"name": "Parameter", "id": "parameter"},
            {"name": "Value", "id": "value"},
            {"name": "Description", "id": "description"},
        ],
        data=cfg_rows,
        sort_action="native",
        filter_action="native",
        page_size=15,
        style_table={"overflowX":"auto"},
        style_cell={"textAlign":"left"},
    )

    # Charts (if data) — фильтр периода 2010–2015
    charts = []
    def trim_pm(df: pd.DataFrame) -> pd.DataFrame:
        if df is None or df.empty:
            return df
        df = df.copy()
        if "pm" in df.columns:
            pm_col = "pm"
        elif "period_month" in df.columns:
            pm_col = "period_month"
        elif "cohort" in df.columns:
            pm_col = "cohort"
        else:
            return df
        df[pm_col] = pd.to_datetime(df[pm_col]).dt.to_period("M").dt.to_timestamp()
        start = pd.Timestamp("2010-01-01")
        end = pd.Timestamp("2015-12-31")
        return df[(df[pm_col] >= start) & (df[pm_col] <= end)]

    bucket = trim_pm(bucket)
    cure = trim_pm(cure)
    default = trim_pm(default)
    pay = trim_pm(pay)
    vint = trim_pm(vint)
    par = trim_pm(par)
    stage = trim_pm(stage)
    roll = trim_pm(roll)
    iss = trim_pm(iss)
    if not bucket.empty:
        fig_bucket = px.area(bucket, x="pm", y="share", color="DPD_bucket", title="Доли бакетов DPD")
        charts.append(dcc.Graph(figure=fig_bucket))
    if not roll.empty:
        # Показать roll-rate из бакета 0 по умолчанию
        rr0 = roll[roll["prev_bucket"] == "0"].copy()
        if not rr0.empty:
            fig_rr0 = px.line(rr0, x="pm", y="rate", color="DPD_bucket", title="Roll-rate из бакета 0")
            charts.append(dcc.Graph(figure=fig_rr0))
    if not cure.empty:
        fig_cure = px.line(cure, x="pm", y="cure_rate", title="Cure rate")
        charts.append(dcc.Graph(figure=fig_cure))
    if not default.empty:
        fig_def = px.line(default, x="pm", y="default_rate", title="Default rate")
        charts.append(dcc.Graph(figure=fig_def))
    if not pay.empty:
        fig_pay = px.line(pay, x="pm", y="actual_vs_scheduled", title="Actual/Scheduled")
        charts.append(dcc.Graph(figure=fig_pay))
    if not vint.empty:
        fig_vint = px.line(vint, x="cohort", y="vintage_pd_12m", title="Vintage PD (12m)")
        charts.append(dcc.Graph(figure=fig_vint))
    if not par.empty:
        fig_par = px.line(par, x="pm", y=["par30","par60","par90"], title="PAR 30/60/90 (баланс)")
        charts.append(dcc.Graph(figure=fig_par))
    if not stage.empty:
        fig_stage = px.area(stage, x="pm", y=["stage1","stage2","stage3"], title="IFRS9 Stage mix (proxy)")
        charts.append(dcc.Graph(figure=fig_stage))
    # Issuance charts (2010–2015)
    issuance_charts = []
    if not iss.empty:
        fig_iss_cnt = px.line(iss, x="pm", y="loans_cnt", title="Выдачи: количество кредитов")
        fig_iss_amt = px.line(iss, x="pm", y="amount_sum", title="Выдачи: сумма (руб)")
        fig_iss_avg = px.line(iss, x="pm", y="amount_avg", title="Выдачи: средний чек (руб)")
        fig_iss_rate = px.line(iss, x="pm", y="rate_avg", title="Выдачи: средняя ставка (%)")
        issuance_charts += [dcc.Graph(figure=fig_iss_cnt), dcc.Graph(figure=fig_iss_amt), dcc.Graph(figure=fig_iss_avg), dcc.Graph(figure=fig_iss_rate)]

    # KPI table (последний месяц) с подсказками
    kpi_children = []
    try:
        if not bucket.empty:
            last = bucket["pm"].max()
            bd_last = bucket[bucket["pm"] == last]
            def get_share(b):
                return float(bd_last.loc[bd_last["DPD_bucket"]==b, "share"].sum())
            kpi_children = [
                html.Tr([html.Th(html.Abbr(title="Последний доступный месяц", children="Период")), html.Td(str(last.date()))]),
                html.Tr([html.Th(html.Abbr(title="Доля счетов без просрочки", children="Доля 0")), html.Td(f"{get_share('0'):.2%}")]),
                html.Tr([html.Th(html.Abbr(title="Доля 1–30 дней просрочки", children="Доля 1–30")), html.Td(f"{get_share('1-30'):.2%}")]),
                html.Tr([html.Th(html.Abbr(title="Доля 31–60 дней просрочки", children="Доля 31–60")), html.Td(f"{get_share('31-60'):.2%}")]),
                html.Tr([html.Th(html.Abbr(title="Доля 61–90 дней просрочки", children="Доля 61–90")), html.Td(f"{get_share('61-90'):.2%}")]),
                html.Tr([html.Th(html.Abbr(title="Доля 90+ дней просрочки (NPL)", children="Доля 90+")), html.Td(f"{get_share('90+'):.2%}")]),
            ]
    except Exception:
        pass

    # Quarterly tables of main metrics (бизнес-ориентированные названия и подсказки)
    quarterly_children = []
    try:
        def to_quarter(df, col):
            q = pd.to_datetime(df[col]).dt.to_period("Q").dt.to_timestamp()
            return df.assign(q=q)

        def fmt_percent_df(df: pd.DataFrame, cols: List[str]) -> pd.DataFrame:
            d = df.reset_index().copy()
            d['q'] = pd.to_datetime(d['q']).dt.to_period('Q').astype(str)
            for c in cols:
                if c in d:
                    d[c] = (d[c].astype(float) * 100.0).round(2).map(lambda x: f"{x:.2f}%")
            return d

        # DPD shares
        if not bucket.empty:
            bq = to_quarter(bucket, "pm").pivot_table(index="q", columns="DPD_bucket", values="share", aggfunc="mean").fillna(0)
            if not bq.empty:
                dpd = fmt_percent_df(bq, [c for c in bq.columns])
                # Переименуем исходные бакеты в человеко-читаемые названия
                dpd = dpd.rename(columns={
                    '0': 'Доля 0',
                    '1-30': 'Доля 1–30',
                    '31-60': 'Доля 31–60',
                    '61-90': 'Доля 61–90',
                    '90+': 'Доля 90+',
                })
                dpd_cols = ["q", "Доля 0", "Доля 1–30", "Доля 31–60", "Доля 61–90", "Доля 90+"]
                dpd_tooltip = {
                    c: {'value': v, 'type': 'markdown'} for c, v in {
                        'q': 'Квартал',
                        'Доля 0': 'Доля счетов без просрочки',
                        'Доля 1–30': 'Доля счетов с просрочкой 1–30 дней',
                        'Доля 31–60': 'Доля счетов с просрочкой 31–60 дней',
                        'Доля 61–90': 'Доля счетов с просрочкой 61–90 дней',
                        'Доля 90+': 'Доля счетов с просрочкой 90+ дней (NPL)'
                    }.items()
                }
                # Debug preview first 3 rows
                preview = dpd[dpd_cols].head(3).to_dict("records")
                quarterly_children += [html.H4("DPD (доли, по счетам)"), dash_table.DataTable(
                    columns=[{"name": c, "id": c} for c in dpd_cols],
                    data=dpd[dpd_cols].to_dict("records"),
                    tooltip_header=dpd_tooltip,
                    sort_action="native", page_size=10,
                    style_table={"overflowX":"auto"}, style_cell={"textAlign":"left"},
                ), html.Details([html.Summary("DPD preview"), html.Pre(str(preview))])]

        # PAR
        if not par.empty:
            parq = to_quarter(par, "pm").groupby("q")[['par30','par60','par90']].mean()
            if not parq.empty:
                par_tbl = fmt_percent_df(parq, ['par30','par60','par90']).rename(columns={'par30':'PAR30','par60':'PAR60','par90':'PAR90'})
                par_cols = ["q","PAR30","PAR60","PAR90"]
                par_tooltip = {
                    "q": {'value': 'Квартал', 'type': 'markdown'},
                    "PAR30": {'value': 'Доля баланса с просрочкой ≥30 дней', 'type': 'markdown'},
                    "PAR60": {'value': 'Доля баланса с просрочкой ≥60 дней', 'type': 'markdown'},
                    "PAR90": {'value': 'Доля баланса с просрочкой ≥90 дней', 'type': 'markdown'},
                }
                preview_par = par_tbl[par_cols].head(3).to_dict("records")
                quarterly_children += [html.H4("PAR (по балансу)"), dash_table.DataTable(
                    columns=[{"name": c, "id": c} for c in par_cols],
                    data=par_tbl[par_cols].to_dict("records"),
                    tooltip_header=par_tooltip,
                    sort_action="native", page_size=10,
                    style_table={"overflowX":"auto"}, style_cell={"textAlign":"left"},
                ), html.Details([html.Summary("PAR preview"), html.Pre(str(preview_par))])]

        # IFRS9 Stage mix
        if not stage.empty:
            stq = to_quarter(stage, "pm").groupby("q")[['stage1','stage2','stage3']].mean()
            if not stq.empty:
                st_tbl = fmt_percent_df(stq, ['stage1','stage2','stage3']).rename(columns={'stage1':'Stage 1','stage2':'Stage 2','stage3':'Stage 3'})
                st_cols = ["q","Stage 1","Stage 2","Stage 3"]
                st_tooltip = {
                    "q": {'value': 'Квартал', 'type': 'markdown'},
                    "Stage 1": {'value': 'Доля баланса в Stage 1 (<30 дней просрочки)', 'type': 'markdown'},
                    "Stage 2": {'value': 'Доля баланса в Stage 2 (30–89 дней)', 'type': 'markdown'},
                    "Stage 3": {'value': 'Доля баланса в Stage 3 (≥90 дней / default)', 'type': 'markdown'},
                }
                preview_st = st_tbl[st_cols].head(3).to_dict("records")
                quarterly_children += [html.H4("IFRS9 Stage mix (proxy)"), dash_table.DataTable(
                    columns=[{"name": c, "id": c} for c in st_cols],
                    data=st_tbl[st_cols].to_dict("records"),
                    tooltip_header=st_tooltip,
                    sort_action="native", page_size=10,
                    style_table={"overflowX":"auto"}, style_cell={"textAlign":"left"},
                ), html.Details([html.Summary("IFRS9 preview"), html.Pre(str(preview_st))])]

        # Collections (cure/default)
        if not cure.empty or not default.empty:
            cuq = to_quarter(cure, "pm").groupby("q")[['cure_rate']].mean() if not cure.empty else pd.DataFrame()
            defq = to_quarter(default, "pm").groupby("q")[['default_rate']].mean() if not default.empty else pd.DataFrame()
            if not cuq.empty or not defq.empty:
                col_tbl = cuq.reset_index().merge(defq.reset_index(), on='q', how='outer')
                col_tbl = fmt_percent_df(col_tbl.set_index('q'), ['cure_rate','default_rate']).rename(columns={'cure_rate':'Cure rate','default_rate':'Default rate'})
                col_cols = ["q","Cure rate","Default rate"]
                col_tooltip = {
                    "q": {'value': 'Квартал', 'type': 'markdown'},
                    "Cure rate": {'value': 'Доля счетов, вернувшихся в 0 из просрочки за квартал', 'type': 'markdown'},
                    "Default rate": {'value': 'Доля счетов, перешедших в дефолт за квартал', 'type': 'markdown'},
                }
                preview_col = col_tbl[col_cols].head(3).to_dict("records")
                quarterly_children += [html.H4("Collections"), dash_table.DataTable(
                    columns=[{"name": c, "id": c} for c in col_cols],
                    data=col_tbl[col_cols].to_dict("records"),
                    tooltip_header=col_tooltip,
                    sort_action="native", page_size=10,
                    style_table={"overflowX":"auto"}, style_cell={"textAlign":"left"},
                ), html.Details([html.Summary("Collections preview"), html.Pre(str(preview_col))])]

        # Payments
        if not pay.empty:
            payq = to_quarter(pay, "pm").groupby("q")[['actual_vs_scheduled']].mean()
            if not payq.empty:
                pay_tbl = payq.reset_index()
                pay_tbl['q'] = pd.to_datetime(pay_tbl['q']).dt.to_period('Q').astype(str)
                pay_tbl['Actual/Scheduled'] = pay_tbl['actual_vs_scheduled'].astype(float).round(2)
                pay_cols = ["q","Actual/Scheduled"]
                pay_tooltip = {
                    "q": {'value': 'Квартал', 'type': 'markdown'},
                    "Actual/Scheduled": {'value': 'Отношение фактических к плановым платежам (среднее за квартал)', 'type': 'markdown'},
                }
                preview_pay = pay_tbl[pay_cols].head(3).to_dict("records")
                quarterly_children += [html.H4("Payments"), dash_table.DataTable(
                    columns=[{"name": c, "id": c} for c in pay_cols],
                    data=pay_tbl[pay_cols].to_dict("records"),
                    tooltip_header=pay_tooltip,
                    sort_action="native", page_size=10,
                    style_table={"overflowX":"auto"}, style_cell={"textAlign":"left"},
                ), html.Details([html.Summary("Payments preview"), html.Pre(str(preview_pay))])]
    except Exception as e:
        quarterly_children = [html.P("Ошибка построения квартальных метрик."), html.Pre(str(e))]

    if not quarterly_children:
        diag = f"bucket={len(bucket)}, par={len(par)}, stage={len(stage)}, cure={len(cure)}, default={len(default)}, pay={len(pay)}"
        quarterly_children = [html.P("Нет данных для квартальных метрик в выбранном периоде."), html.Small(diag)]

    # Tabs
    # Описания вкладок
    tab_desc = {
        "Config": "Таблица параметров конфигурации симуляции с пояснениями.",
        "DPD": "Распределение по бакетам просрочки и пример roll-rate из бакета 0.",
        "PAR": "Показатели PAR 30/60/90 по балансу (качество портфеля).",
        "IFRS9": "IFRS9 proxy: доли Stage 1/2/3 по балансу.",
        "Payments": "Дисциплина платежей: отношение фактических к плановым платежам.",
        "Vintages": "Vintage PD 12m по когортам выдачи.",
        "Quarterly": "Квартальная сводка основных риск‑метрик (средние значения).",
    }
    tabs = dcc.Tabs(children=[
        dcc.Tab(label="Config", children=[html.P(tab_desc["Config"]), cfg_table]),
        dcc.Tab(label="DPD", children=[html.P(tab_desc["DPD"]), html.Table(kpi_children, style={"border":"1px solid #ccc","marginBottom":"12px"})] + [c for c in charts if getattr(c, 'figure', None) and getattr(c.figure, 'layout', None) and ('DPD' in (c.figure.layout.title.text or '') or 'Roll-rate' in (c.figure.layout.title.text or ''))]),
        dcc.Tab(label="PAR", children=[html.P(tab_desc["PAR"])] + [c for c in charts if getattr(c, 'figure', None) and getattr(c.figure, 'layout', None) and ('PAR' in (c.figure.layout.title.text or ''))]),
        dcc.Tab(label="IFRS9", children=[html.P(tab_desc["IFRS9"])] + [c for c in charts if getattr(c, 'figure', None) and getattr(c.figure, 'layout', None) and ('IFRS9' in (c.figure.layout.title.text or ''))]),
        dcc.Tab(label="Payments", children=[html.P(tab_desc["Payments"])] + [c for c in charts if getattr(c, 'figure', None) and getattr(c.figure, 'layout', None) and ('Actual/Scheduled' in (c.figure.layout.title.text or ''))]),
        dcc.Tab(label="Vintages", children=[html.P(tab_desc["Vintages"])] + [c for c in charts if getattr(c, 'figure', None) and getattr(c.figure, 'layout', None) and ('Vintage PD' in (c.figure.layout.title.text or ''))]),
        dcc.Tab(label="Issuance", children=[html.P("Аналитика по выданному портфелю (2010–2015): объём, кол-во, средний чек и ставка."), *issuance_charts]),
        dcc.Tab(label="Quarterly", children=[html.P(tab_desc["Quarterly"])] + quarterly_children),
        dcc.Tab(label="NCL", children=build_ncl_tab(conn)),
    ])

    # Навигационная панель
    navbar = html.Div([
        html.Div([
            html.H1("📊 NCL Analytics Platform", style={"margin": 0, "color": "#2d3748", "fontSize": "24px"}),
            html.P("Дашборд аналитики и отчетности", style={"margin": "5px 0", "color": "#718096", "fontSize": "14px"}),
        ], style={"flex": 1}),
        html.Div([
            html.A("🏠 Главная", href="http://localhost:8000", style={"padding": "8px 16px", "margin": "0 10px", "background": "#667eea",
                          "color": "white", "borderRadius": "8px", "textDecoration": "none",
                          "display": "inline-block", "fontWeight": "600", "fontSize": "14px"}),
            html.A("🤖 AI-агент", href="http://localhost:8501", style={"padding": "8px 16px", "background": "#38a169",
                          "color": "white", "borderRadius": "8px", "textDecoration": "none",
                          "display": "inline-block", "fontWeight": "600", "fontSize": "14px"}),
        ], style={"display": "flex", "alignItems": "center"}),
    ], style={"display": "flex", "justifyContent": "space-between", "alignItems": "center",
              "padding": "20px 40px", "background": "white", "boxShadow": "0 2px 4px rgba(0,0,0,0.1)",
              "marginBottom": "20px"})
    
    app.layout = html.Div([
        navbar,
        html.Div([
            html.H2("Risk Dashboard (Read-only)", style={"margin": "20px 0 10px 0"}),
            html.P("Просмотр конфигурации, описаний параметров и ключевых риск-метрик портфеля за 2010–2015."),
            tabs
        ], style={"margin":"20px"})
    ])

    return app


def main() -> None:
    """CLI для запуска дашборда (read‑only)."""
    parser = argparse.ArgumentParser(description="Run Risk Dashboard (read-only)")
    parser.add_argument("--conn", default="sqlite:///credit_sim.db")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8050)
    args = parser.parse_args()

    project_root = Path(__file__).resolve().parents[2]
    cfg_path = project_root / "credit_simulation" / "config" / "config.toml"
    app = build_app(args.conn, cfg_path)
    app.run_server(host=args.host, port=args.port, debug=False)


if __name__ == "__main__":
    main()
