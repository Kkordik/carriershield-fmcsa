# DESIGN.md — CarrierShield by VelaGrid (Editorial Industrialism Spec)

Этот файл является источником правды по UI/UX для `carriershield-fmcsa` и реализует стандарт `/home/user/orca/projects/niche-catalogs/docs/DESIGN_METHODOLOGY.md`.

## 1. Эстетическое направление
**«US Freight Compliance Broadsheet / Editorial Industrialism»** (в духе Ramp, Mercury, Financial Times, Stripe Docs) — строгий, вызывающий мгновенное доверие американского брокера инструмент проверки, **без** тёмного крипто-градиентного hero и **без** шаблонных AI-карточек.

## 2. Токены цвета (Strict Palette)
- `--bg-canvas: #F8F7F4` (тёплая архитектурная бумага — основной фон страниц)
- `--bg-surface: #FFFFFF` (рабочие таблицы, панели отчётов, инпуты)
- `--bg-subtle: #F0EEE8` (вторичные секции, заголовки таблиц, hover-строки)
- `--bg-terminal: #12151A` (ТОЛЬКО для блоков `curl` / JSON-кода и верхней тонкой статус-ленты)
- `--ink-primary: #111315` (заголовки и основной текст)
- `--ink-secondary: #4B515A` (описания, пояснения)
- `--ink-muted: #6C727D` (подписи, метки, метаданные)
- `--rule: #DFDDD5` (1px конструктивные линии-разделители)
- `--rule-strong: #C5C1B6` (акцентные линии таблиц и инпутов)
- `--accent: #0F5132` (глубокий функциональный forest-green — основная кнопка действия и активный акцент)
- `--accent-hover: #0B3D26`
- `--accent-soft: #E8F3EC`
- Семантические статусы риска (строго с контрастом ≥ 4.5:1):
  - `LOW`: текст `#14532D`, фон `#DCFCE7`, линия `#86EFAC`
  - `MODERATE`: текст `#92400E`, фон `#FEF3C7`, линия `#FCD34D`
  - `HIGH`: текст `#9A3412`, фон `#FFEDD5`, линия `#FDBA74`
  - `CRITICAL`: текст `#991B1B`, фон `#FEE2E2`, линия `#FCA5A5`

## 3. Типографика (Self-Hosted WOFF2 в `app/static/fonts/` для строгого CSP `default-src 'self'`)
- **Display (`h1`, `h2`):** `Newsreader` (Variable/600, `letter-spacing: -0.025em`, `line-height: 1.08`) с надёжным fallback `Georgia, "Times New Roman", serif`.
- **UI Body:** `IBM Plex Sans` (400, 500, 600) с fallback `-apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`.
- **Tabular / Code / USDOT:** `IBM Plex Mono` (400, 500, 600) + `font-variant-numeric: tabular-nums` на всех цифрах, USDOT, датах, пробеге и скоринге.

## 4. Ключевые UX/CRO-изменения для `carriershield-fmcsa`
1. **Компактная светлая шапка (Desktop + Mobile):**
   - 1px нижняя линия `#DFDDD5`, фон `#F8F7F4`.
   - На мобильном `<640px`: одна компактная строка (`≤ 56px`) с логотипом слева + кнопкой `Pro ($49)` справа, а 3 текстовые ссылки (`Lookup`, `Batch`, `API Docs`) — в аккуратной горизонтальной полоске под ним (никакого 200px вертикального стека!).
2. **Асимметричный Hero (56% / 44%) на главной (`index.html`):**
   - **Слева:** строгий редакционный заголовок *«Verify a U.S. carrier before you sign the rate confirmation.»* + конкретный подзаголовок без ИИ-штампов + единая строгая панель поиска (USDOT / Name + State + `Screen Carrier`) + 3 компактные строчные ссылки-примеры (`264184 Schneider`, `239039 FedEx Freight`, `80806 J.B. Hunt`) + строка микро-доверия (*«Free instant lookup · No login · Direct US DOT / FMCSA az4n-8mr2»*).
   - **Справа (Live/Synthetic Specimen — главный конверсионный триггер!):** реалистичный, чётко промаркированный образец тревожного отчёта **`SYNTHETIC EXAMPLE · NOT A REAL CARRIER`** (`USDOT 0000000 — DEMO FREIGHT BROKERAGE RISK SPECIMEN`, **`80 / 100 · HIGH RISK`**) с 4 реальными правилами в компактном виде (`ZERO_POWER_UNITS +25`, `RECENT_RECORD_AGE +25`, `MCS150_OVERDUE +18`, `FREE_WEBMAIL +8`, `PO_BOX_ADDRESS +10` — с подписью почему брокер остановил бы отгрузку).
3. **Замена 3 одинаковых AI-карточек на «Редакционный реестр правил» (Ruled Ledger):**
   - Вместо 3 одинаковых `rounded-2xl` карточек — чёткая двухколоночная секция: слева краткое объяснение детерминированной модели (0–100, без чёрного ящика), справа — структурированный **реестр всех 7 правил** с `1px` линиями, моноширинными кодами (`+45`, `+25`, `+18`, `-8`) и чёткими формулировками.
4. **Секция Сравнения + REST API (без белых дыр на тёмном фоне!):**
   - Слева — строгая печатная таблица сравнения `CarrierShield Pro ($49/mo)` vs `Carrier411 ($149–$249/mo)`.
   - Справа — чистый блок `Batch Screener & Developer API` в **светлой** рамке с аккуратным **тёмным терминалом (`#12151A`) только для самой команды `curl`**, полностью читаемой без обрезки (с кнопкой `Copy` и переносом строк), плюс 2 скромные мета-метрики в тон холста (`JSON · CSV · SSR` и `12h FMCSA Cache`).
5. **Конверсионная форма Pro Early Access:**
   - Чёткий блок **«What happens next»** (3 пронумерованных шага) + микро-доверие под кнопкой (*«No credit card · No spam · Early access for freight brokerages & TMS teams»*) + честная пометка, что автоматические алерты отзыва страховок и 500-carrier батчи выдаются в Pro Early Access.
6. **Страница `/carrier/{dot_number}` (pSEO) и `/batch`:**
   - Перевести на единую светлую editorial-industrial палитру (верхний блок отчёта — чёткий белый/бумажный бланк с крупным табличным индикатором риска справа, 1px линиями, отличной читаемостью для печати/PDF, и встроенным блоком Watchlist внизу).
   - На `/batch`: синхронизировать `placeholder` и `curl`-пример с публичными Fortune-500 USDOT (`264184`, `239039`, `80806`, `21800`) — убрать старые `5841326` и `223009`!

## 5. Проверка перед сдачей
Обязательно пройти **4-шаговый визуальный цикл** (headless Chromium на `1440×900`, `1440×2400`, `/carrier/264184`, `/batch` и `390×844` mobile → открыть все PNG через `Read` → исправить все дефекты → прогнать `.venv/bin/pytest -v`).
