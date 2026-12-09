"""
Основной модуль AI-агента для работы с данными кредитной симуляции.
"""

import logging
from typing import Optional, List, Dict, Any
from pathlib import Path

from langchain_community.agent_toolkits.sql.base import create_sql_agent
from langchain_community.agent_toolkits.sql.toolkit import SQLDatabaseToolkit
from langchain_community.utilities import SQLDatabase
from langchain.agents import AgentType
from langchain_openai import ChatOpenAI
from langchain_anthropic import ChatAnthropic
from sqlalchemy import create_engine, text

from config import AgentConfig
from logging_utils import log_agent_interaction, log_sql_event
from rate_limit import RateLimiter
from sql_guard import READ_ONLY_MESSAGE, is_read_only_sql, readonly_sqlite_uri


class CreditSimulationAgent:
    """
    AI-агент для анализа данных кредитной симуляции.
    
    Использует LangChain SQL Agent для ответов на вопросы о кредитном портфеле.
    
    Attributes:
        config: Конфигурация агента
        logger: Логгер
        db: SQLDatabase объект LangChain
        llm: Языковая модель (OpenAI или Anthropic)
        agent: SQL-агент LangChain
    """
    
    # Детальное описание структуры БД и бизнес-контекста
    DB_CONTEXT = """
    # Структура базы данных NCL Credit Simulation
    Источник правды о схеме — спека openspec/specs/data-storage, о метриках — openspec/specs/risk-analytics.

    ## Таблицы

    ### 1. loan_issue — выдачи кредитов (модуль 1)
    - loan_id: ID кредита (PRIMARY KEY)
    - issue_date: дата выдачи (YYYY-MM-DD)
    - cohort_month: месяц выдачи для винтажного анализа (YYYY-MM-01)
    - loan_amount: сумма кредита, руб.
    - interest_rate: годовая ставка, % (например 18.5)
    - term_months: срок, мес.
    - product_type: тип продукта
    - macro_rate_cbr, macro_employment_rate, macro_unemployment_rate, macro_index: макро на месяц выдачи
    - season_k_issue, season_k_amount, season_period_name: сезонность выдачи
    - batch_id, created_at: технические поля

    ### 2. credit_fact_history — помесячная жизнь кредитов (модуль 2)
    Одна строка на кредит и месяц, от MOB 0 до последней строки со статусом repaid или written_off.
    - loan_id, MOB (месяцев с выдачи, 0 — месяц выдачи)
    - period_month: ПОСЛЕДНИЙ день месяца (YYYY-MM-28/29/30/31). Для группировки по месяцу используй substr(period_month, 1, 7).
    - DPD_bucket: '0', '1-30', '31-60', '61-90', '90+'
    - overdue_days: DPD — возраст самой старой неоплаченной суммы, дней
    - balance_principal: весь непогашенный основной долг (включая просроченный) на конец месяца
    - overdue_principal, overdue_interest: просроченные тело и проценты
    - interest_scheduled: проценты, начисленные за месяц
    - scheduled_payment: плановый аннуитет (0 после окончания срока и во взыскании)
    - actual_payment: всё, что внесено за месяц = paid_principal + paid_interest
    - paid_principal, paid_interest: погашенные тело и проценты
    - recovery_amount: взыскание после дефолта
    - write_off_principal, write_off_interest: списание (через 24 месяца после дефолта)
    - status: 'active' | 'default' (дефолт и месяцы взыскания) | 'repaid' | 'written_off'. ВСЕ значения в нижнем регистре.
    - migration_scenario: 'base' | 'early_repay' | 'tech_delay' | 'jump' | 'partial_repay' | 'post_maturity' | 'recovery' | 'write_off'
    - macro_rate_cbr, macro_employment_rate, season_factor: драйверы месяца
    - batch_id, created_at: технические поля

    ### 3. macro_params_log — макро по месяцам
    - year_month (YYYY-MM-01), rate_cbr, employment_rate, unemployment_rate, macro_index, k_macro_calculated, source

    ### 4. ncl_monthly, ncl_annual, ncl_parameters — результаты модуля 3 (NCL / Cost of Risk)
    Заполняются командой python -m credit_simulation.src.ncl. Доли и ставки — ДОЛИ ЕДИНИЦЫ (0.056 = 5.6%).
    - ncl_monthly: period_month (ПЕРВОЕ число месяца, YYYY-MM-01), gross (портфель), reserve (резерв ECL),
      write_offs, recoveries, s3_ead, s3_reserve, new_defaults, new_default_ead, provision_charge,
      cor_annualized (CoR месяца в годовом выражении), coverage (резерв / портфель), stage2_share, stage3_share,
      stage3_coverage (резерв Stage 3 / EAD Stage 3)
    - ncl_annual: year, provision_charge, write_offs, recoveries, avg_gross, new_defaults, new_default_ead,
      reserve_end, coverage_end, stage3_share_end, stage3_coverage_end, cor (Cost of Risk года), ncl_rate
    - ncl_parameters: parameter ('pd12' | 'pd_lifetime' | 'ttd12' | 'ttd_lifetime' | 'recovery' | 'lgd' |
      'discounted' | 'window_start' | 'window_end' | 'pd12_seg' | 'pd_lifetime_seg' | 'min_segment_obs' |
      'lgd_year' (LGD по году дефолта, key = год) | 'ead_factor12' | 'ead_factor_lifetime' (EAD при дефолте / EAD
      строки, key = бакет) | 'ead_factor12_seg' | 'ead_factor_lifetime_seg'),
      key (бакет '0'/'1-30'/'31-60'/'61-90', сегмент 'бакет|группа MOB' вида '0|13-24' для *_seg, месяц j после
      дефолта, 'all' или месяц окна), value, observations. Если NCL считался с прогнозной поправкой, есть ещё строки
      'fl_beta' (чувствительность PD к ставке ЦБ после сжатия, key = 'rate_cbr'), 'fl_beta_raw' (оценка до сжатия),
      'fl_beta_se' (её стандартная ошибка), 'fl_beta_prior' (key 'mean'/'sd'), 'fl_z_mean', 'fl_z_range', 'fl_z_bounds' (key 'low'/'high': диапазон ставки окна оценки, за который поправка не экстраполируется), 'fl_horizon', 'fl_bounds'
      (key 'low'/'high'), 'fl_lgd_recent' (key 'months': LGD по дефолтам последних N месяцев в прогнозном режиме),
      'fl_weight' и 'fl_shift' (key = имя сценария: 'base', 'negative', 'positive')

    ## Определения метрик
    - Дефолт: первое попадание кредита в '90+'; дальше статус 'default' до погашения или списания.
      Первый дефолт кредита — строка с status = 'default' и минимальным MOB.
    - EAD: balance_principal + overdue_interest в строке первого дефолта.
    - PAR30/60/90: доля SUM(balance_principal) строк с overdue_days >= 30/60/90 в SUM(balance_principal) месяца.
    - Стадии IFRS9 (прокси, по балансу): Stage 1 — overdue_days < 30; Stage 2 — 30–89; Stage 3 — 90 и больше.
    - Cure rate: доля кредитов с бакетом прошлого месяца '1-30'/'31-60'/'61-90', оказавшихся в '0'.
    - Default rate: первые дефолты месяца / кредиты со статусом 'active' в прошлом месяце.
    - Vintage PD 12m: доля кредитов когорты (loan_issue.cohort_month) с первым дефолтом при MOB 0–11.
    - Recovery rate: SUM(recovery_amount) по кредиту / его EAD. LGD = 1 − recovery rate (около 0.6 до кризиса, выше у дефолтов 2014–2015: взыскание падает при макрострессе).
    - Provision charge = резерв(t) − резерв(t−1) + списания(t). Cost of Risk = Σ charge / средний портфель.
      NCL rate = списания / средний портфель. Готовые значения — в таблицах ncl_* (не пересчитывай их по факту).

    ## Период данных
    Выдачи 2010-01 … 2015-12 (кризис 2014–2015). Факт продолжается после 2015 года, пока кредиты не закроются;
    для метрик портфеля ограничивай period_month 2010–2015.

    ## Примеры запросов

    ### Выдачи по месяцам
    ```sql
    SELECT substr(issue_date, 1, 7) AS month, COUNT(*) AS loans, ROUND(SUM(loan_amount), 2) AS amount
    FROM loan_issue GROUP BY month ORDER BY month;
    ```

    ### PAR30 по месяцам
    ```sql
    SELECT substr(period_month, 1, 7) AS month,
           ROUND(100.0 * SUM(CASE WHEN overdue_days >= 30 THEN balance_principal ELSE 0 END)
                 / NULLIF(SUM(balance_principal), 0), 2) AS par30_pct
    FROM credit_fact_history
    WHERE period_month <= '2015-12-31'
    GROUP BY month ORDER BY month;
    ```

    ### Активные кредиты на конец 2015 года
    ```sql
    SELECT COUNT(*) FROM credit_fact_history
    WHERE status = 'active' AND substr(period_month, 1, 7) = '2015-12';
    ```

    ### Новые дефолты по годам
    ```sql
    SELECT substr(period_month, 1, 4) AS year, COUNT(*) AS new_defaults
    FROM (SELECT loan_id, MIN(period_month) AS period_month
          FROM credit_fact_history WHERE status = 'default' GROUP BY loan_id)
    GROUP BY year ORDER BY year;
    ```

    ### Cost of Risk и NCL rate по годам, %
    ```sql
    SELECT year, ROUND(100 * cor, 2) AS cor_pct, ROUND(100 * ncl_rate, 2) AS ncl_rate_pct,
           ROUND(100 * coverage_end, 2) AS coverage_pct
    FROM ncl_annual ORDER BY year;
    ```

    ## Рекомендации
    1. База открыта только на чтение: пиши только SELECT.
    2. ROUND(..., 2) для процентов и сумм; NULLIF в знаменателе.
    3. Значения статусов и бакетов — строки в кавычках, в нижнем регистре.
    4. Для топ-N — ORDER BY + LIMIT.
    """
    
    def __init__(self, config: AgentConfig):
        """
        Инициализация агента.
        
        Args:
            config: Объект конфигурации AgentConfig
        """
        self.config = config
        self.logger = config.setup_logging()
        
        self.logger.info(f"Инициализация AI-агента (provider={config.llm_provider})")
        
        # Проверка существования БД
        if not Path(config.db_path).exists():
            raise FileNotFoundError(f"База данных не найдена: {config.db_path}")
        
        # Подключение к БД только на чтение: запись невозможна ни через модель, ни через run_raw_sql
        db_uri = readonly_sqlite_uri(config.db_path)
        self.engine = create_engine(db_uri, echo=config.verbose)
        self.db = SQLDatabase(self.engine)
        
        self.logger.info(f"Подключение к БД: {config.db_path}")
        
        # Инициализация LLM и лимита запросов к ней (у заглушки лимита нет)
        self._init_llm()
        self.rate_limiter = RateLimiter(
            0 if config.llm_provider == "stub" else config.openai_max_requests_per_minute)
        
        # Создание SQL-агента
        self._create_agent()
        
        self.logger.info("AI-агент успешно инициализирован")
    
    def _init_llm(self):
        """Инициализировать языковую модель."""
        if self.config.llm_provider == "openai":
            self.logger.info(f"Инициализация OpenAI (model={self.config.openai_model})")
            self.llm = ChatOpenAI(
                model=self.config.openai_model,
                temperature=self.config.openai_temperature,
                max_tokens=self.config.openai_max_tokens,
                api_key=self.config.get_api_key()
            )
        elif self.config.llm_provider == "anthropic":
            self.logger.info(f"Инициализация Anthropic (model={self.config.anthropic_model})")
            self.llm = ChatAnthropic(
                model=self.config.anthropic_model,
                temperature=self.config.openai_temperature,  # Используем ту же температуру
                api_key=self.config.get_api_key()
            )
        elif self.config.llm_provider == "stub":
            from stub_llm import StubSQLLLM
            self.logger.info("Инициализация заглушки LLM (без внешнего API)")
            self.llm = StubSQLLLM()
        else:
            raise ValueError(f"Неизвестный провайдер: {self.config.llm_provider}")
    
    def _create_agent(self):
        """Создать SQL-агента."""
        # Создание toolkit
        self.toolkit = SQLDatabaseToolkit(db=self.db, llm=self.llm)
        
        # Промпт с контекстом
        prefix = f"""
        Ты - эксперт по анализу данных кредитного портфеля банка NCL.
        У тебя есть доступ к базе данных с информацией о кредитах, выданных с 2010 по 2015 год.
        
        {self.DB_CONTEXT}
        
        Твоя задача:
        1. Понять вопрос пользователя о кредитном портфеле
        2. Составить корректный SQL-запрос к SQLite базе данных
        3. Проанализировать результаты
        4. Дать понятный ответ с бизнес-интерпретацией
        
        Важные правила:
        - ВСЕГДА проверяй схему таблиц перед запросом (используй инструмент sql_db_schema)
        - Используй правильные имена колонок (они указаны выше)
        - Для дат используй формат YYYY-MM-DD
        - Округляй числа до 2 знаков после запятой
        - Для процентов умножай на 100
        - Отвечай ТОЛЬКО на русском языке
        - Если не уверен в структуре - сначала проверь схему таблицы
        - Проверяй результаты на пустоту и NULL
        
        Примеры хороших ответов:
        - "В базе данных 50,432 кредита. Период: 2010-01-01 до 2015-12-31."
        - "PAR30 на декабрь 2015 составил 8.3%, что на 2.1% выше, чем год назад."
        - "Топ-3 месяца по выдачам: май 2013 (2.5 млрд руб), июнь 2013 (2.4 млрд), апрель 2013 (2.3 млрд)"
        
        Если запрос вернул пустой результат - сообщи об этом явно и предложи альтернативу.
        """
        
        suffix = """
        Начинаем! Помни порядок: 
        1. Проверь схему таблиц
        2. Составь SQL
        3. Выполни запрос
        4. Проанализируй результат
        5. Дай понятный ответ на русском языке
        
        Вопрос пользователя: {input}
        
        Ход рассуждений: {agent_scratchpad}
        """
        
        # Создание агента
        self.agent = create_sql_agent(
            llm=self.llm,
            toolkit=self.toolkit,
            agent_type=AgentType.ZERO_SHOT_REACT_DESCRIPTION,
            verbose=self.config.verbose,
            prefix=prefix,
            suffix=suffix,
            max_iterations=15,
            max_execution_time=120,
            early_stopping_method="generate",
            handle_parsing_errors=True
        )
    
    def query(self, question: str) -> Dict[str, Any]:
        """
        Задать вопрос агенту.
        
        Args:
            question: Вопрос на естественном языке
            
        Returns:
            Словарь с результатами:
            - success: bool - успешность выполнения
            - question: str - исходный вопрос
            - answer: str - ответ агента
            - error: Optional[str] - текст ошибки если была
        """
        self.logger.info(f"Получен вопрос: {question}")
        import time
        self.rate_limiter.acquire()
        t0 = time.perf_counter()
        try:
            response = self.agent.invoke({"input": question})
            answer = response.get("output", "")
            dt = (time.perf_counter() - t0) * 1000.0
            self.logger.info(f"Ответ получен успешно (длина: {len(answer)} символов, {dt:.0f} ms)")
            # JSONL лог
            log_agent_interaction(
                self.config.history_file,
                question=question,
                success=True,
                answer=answer,
                latency_ms=dt,
            )
            return {
                "success": True,
                "question": question,
                "answer": answer,
                "error": None
            }
        except Exception as e:
            dt = (time.perf_counter() - t0) * 1000.0
            self.logger.error(f"Ошибка при обработке вопроса: {e}", exc_info=True)
            log_agent_interaction(
                self.config.history_file,
                question=question,
                success=False,
                error=str(e),
                latency_ms=dt,
            )
            return {
                "success": False,
                "question": question,
                "answer": None,
                "error": str(e)
            }
    
    def get_table_info(self, table_name: Optional[str] = None) -> str:
        """
        Получить информацию о таблицах базы данных.
        
        Args:
            table_name: Название конкретной таблицы (если None - все таблицы)
            
        Returns:
            Строка с описанием структуры таблиц
        """
        if table_name:
            return self.db.get_table_info_no_throw([table_name])
        return self.db.get_table_info()
    
    def run_raw_sql(self, sql: str) -> Any:
        """
        Выполнить сырой SQL-запрос (для отладки и прямых запросов).
        
        Args:
            sql: SQL-запрос
            
        Returns:
            Результат выполнения запроса
        """
        self.logger.debug(f"Выполнение raw SQL: {sql}")
        if not is_read_only_sql(sql):
            log_sql_event(
                self.config.history_file,
                name="raw_sql",
                sql=sql,
                success=False,
                rowcount=0,
                duration_ms=0.0,
                error=READ_ONLY_MESSAGE,
            )
            raise PermissionError(READ_ONLY_MESSAGE)
        import time
        t0 = time.perf_counter()
        try:
            result = self.db.run(sql)
            rows = len(result) if result else 0
            dt = (time.perf_counter() - t0) * 1000.0
            self.logger.debug(f"SQL выполнен успешно, строк: {rows}, {dt:.0f} ms")
            log_sql_event(
                self.config.history_file,
                name="raw_sql",
                sql=sql,
                success=True,
                rowcount=rows,
                duration_ms=dt,
            )
            return result
        except Exception as e:
            dt = (time.perf_counter() - t0) * 1000.0
            self.logger.error(f"Ошибка выполнения SQL: {e}")
            log_sql_event(
                self.config.history_file,
                name="raw_sql",
                sql=sql,
                success=False,
                rowcount=0,
                duration_ms=dt,
                error=str(e),
            )
            raise
    
    def get_example_questions(self) -> List[str]:
        """
        Получить список примеров вопросов для агента.
        
        Returns:
            Список строк с примерами вопросов
        """
        return [
            # Общая статистика
            "Сколько всего кредитов в базе данных?",
            "Какой период данных в базе?",
            "Какой общий объем выдач в рублях?",
            "Какой средний размер кредита?",
            "Какая средняя процентная ставка?",
            
            # Анализ выдач
            "Покажи топ-5 месяцев по объему выдач",
            "Как менялся объем выдач по годам?",
            "Какая сезонность в выдачах по месяцам года?",
            "Какая динамика среднего чека по месяцам?",
            "Какая динамика процентных ставок по месяцам?",
            
            # Риск-метрики
            "Какая доля портфеля находится в просрочке 30+ дней?",
            "Покажи распределение кредитов по DPD бакетам",
            "Какая динамика PAR30 по месяцам?",
            "Какой PAR60 и PAR90 на последнюю дату?",
            "Сколько кредитов в дефолте?",
            
            # IFRS9
            "Покажи IFRS9 stage mix на последнюю дату",
            "Как менялся stage mix по месяцам в 2014-2015?",
            
            # Макроэкономика
            "Как менялась ставка ЦБ по годам?",
            "Какая корреляция между ставкой ЦБ и объемом выдач?",
            "Как влияла безработица на просрочку?",
            "Покажи макропоказатели в период кризиса 2014-2015",
            
            # Платежи
            "Какое соотношение фактических и плановых платежей?",
            "Сколько кредитов было закрыто досрочно?",
            "Какой средний фактический платеж по месяцам?",
            
            # Vintage analysis
            "Покажи vintage analysis для когорт 2010 года",
            "Какие когорты показали худшую просрочку?",
            "Какой средний MOB для дефолтных кредитов?",
            "Сравни качество когорт 2010 и 2014 годов",
            
            # Продукты
            "Какое распределение выдач по типам продуктов?",
            "Какой продукт показывает лучшее качество?",
            
            # Cure и Default rates
            "Какой cure rate за последний год?",
            "Какой default rate по когортам?",
            "Сколько кредитов вернулось из просрочки в current?"
        ]


if __name__ == "__main__":
    # Простой тест агента
    from config import load_config
    
    print("🔧 Тест AI-агента\n")
    
    try:
        # Загрузка конфигурации
        config = load_config()
        print(f"✅ Конфигурация загружена ({config.llm_provider})")
        
        # Создание агента
        agent = CreditSimulationAgent(config)
        print(f"✅ Агент создан\n")
        
        # Тестовый вопрос
        test_question = "Сколько всего кредитов в базе данных?"
        print(f"❓ Вопрос: {test_question}\n")
        
        result = agent.query(test_question)
        
        if result["success"]:
            print(f"💡 Ответ:\n{result['answer']}\n")
            print("✅ Тест пройден!")
        else:
            print(f"❌ Ошибка: {result['error']}")
    
    except Exception as e:
        print(f"❌ Ошибка: {e}")

