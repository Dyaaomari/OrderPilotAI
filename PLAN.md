# خطة عمل المرحلة الثانية — OrderPilot AI (فريق من 4 أعضاء)

## السياق
- **المرجع الملزِم:** مقترح المرحلة الأولى (OrderPilot AI — وكيل للتحقق من إمكانية تنفيذ الطلب والتعافي من الأعطال قبل الالتزام، لمطابخ الطعام المنزلية في الأردن). أي انحراف جوهري عن المشكلة أو المسار = استبعاد.
- **معيار الحكم:** دليل المرحلة الثانية (100 نقطة: تشغيل وثبات 30، عمق الوكيل 25، فحص سريع 25، كود وتوثيق وبيانات 10، أثر 10).
- **الوضع:** نبدأ من الصفر اليوم **الأربعاء 9/12/2026**. التسليم **15/12 الساعة 11:59 م** (هدفنا الداخلي: التسليم قبل **15/12 الساعة 6 م**).
- **الفريق:** 4 أعضاء — العضو 1 AI Agent، العضو 2 Backend & Database، العضو 3 Logistics & Business Logic، العضو 4 Frontend & Testing.

---

## 1. ما يجب أن يتحقق (من المرحلة الأولى — حرفياً)
**تعريف الإنجاز (Definition of Done):** نموذج محلي قابل للتشغيل يعرض 6 حالات:
1. طلب عادي ينجح. 2. عرض توصيل منتهي الصلاحية (stale quote) → إعادة تخطيط. 3. نقص مخزون. 4. بديل الاستلام (pickup). 5. رفض صاحب المطبخ. 6. التزام موافَق عليه ومُتحقَّق منه — مع إظهار السجل في قاعدة البيانات وملف PDF للتأكيد.

**قيود ملزمة من المقترح:**
- المكدّس: Python، LangGraph (حالة + توجيه أدوات + interrupt للموافقة)، LLM بأدوات (Gemini)، SQLite، FastAPI sandbox منفصل، Streamlit، pytest، Git. لا تدريب نماذج. **المُدقِّق (validator) حتمي.**
- **سياسة القرار:** فلترة على مخزون الوصفة، فترات الإنتاج، ملاءمة الطعام، صلاحية العرض، نافذة الوصول، سقف الرسوم، الحد الأدنى للمساهمة. الترتيب: أقل رسوم توصيل ثم أبكر وصول. **المساهمة = الإيراد − (المكونات + التغليف + العمالة المتغيرة + توصيل يدفعه التاجر).** ممنوع اختلاق أسعار أو توفّر.
- **حدود الأمان:** لا تأكيد/حجز/حجز مندوب/إلغاء/تغيير سعر/استبدال بدون موافقة صريحة؛ لا دفع. **الموافقة مفروضة في الكود** (وليس بالـprompt): الالتزام يتطلب `plan_version` + `plan_hash` موافَق عليهما.
- **الموثوقية:** معاملة SQLite + مفتاح idempotency + outbox متين لإعادة محاولة أعمال الملف/API دون تكرار. الفشل الجزئي يُعرض "pending" لا "success". التحقق مجدداً بعد الموافقة (حداثة العرض والحالة) → إن تقادم: إعادة تخطيط وطلب موافقة جديدة.
- **البيانات:** 100% مصطنعة بمولّد Python بـseed ثابت. الأحجام: 300 حالة طلب/حدث (200 تطوير + 100 held-out موسومة مسبقاً)، 20 منتجاً و40 مكوّناً، 30 يوم سعة، 120 عرض توصيل. لا أسماء/أرقام/عناوين حقيقية.
- **المقاييس (فرضيات تُقاس):** منع الالتزام غير الممكن 100%، نجاح التعافي ≥90%، دقة القرار ≥90%، الزمن −40%، رسوم التوصيل −10%، التزامات غير آمنة/مكررة = 0.

## 2. ما سيحاسبنا عليه المحكّم (وكيف نغطيه)
| البند | النقاط | كيف نضمنه | المسؤول |
|---|---|---|---|
| يعمل بالتعليمات دون تدخل | 10 | `README` + `setup` بأمر واحد + `.env.example` + تجربة على جهاز عضو لم يبنِه | 4 (+1) |
| اكتمال المسار من المدخل للإجراء | 10 | الحالات الست تعمل end-to-end | 1 |
| الثبات وتغيّر المدخلات | 6 | اختبارات تكرار + مدخلات لهجة مختلفة | 4 |
| عدم الانهيار عند مدخل غريب | 4 | معالجة أخطاء في كل أداة + طلب توضيح بدل crash | الكل |
| تقسيم الهدف لخطوات بنفسه | 8 | الـLLM يختار ترتيب الأدوات ديناميكياً؛ عرض "خطة الوكيل" في الواجهة | 1 |
| استدعاء حقيقي لأداتين خارجيتين | 7 | SQLite (عبر طبقة repository) + Courier FastAPI عبر HTTP حقيقي (عملية منفصلة) | 2 + 3 |
| إجراء حقيقي يمكن التحقق منه | 6 | سجل order/reservation في SQLite + PDF على القرص + task_id من courier API + audit log | 2 + 3 |
| موافقة بشرية منفَّذة | 4 | LangGraph `interrupt` + أزرار Approve/Edit/Reject + فحص في الكود | 1 + 4 |
| الفحص السريع (مدخل جديد) | 10 | 100 حالة held-out + تدريب على مدخلات غير مألوفة | الكل |
| كل عضو يشرح جزءه | 3+6 | جلسة تدريب أسئلة يوم 14/12 | الكل |
| تنظيم الكود | 3 | هيكل واضح، type hints، مراجعة PR من العضو 1 | الكل |
| README دقيق | 3 | — | 4 |
| وصف تقني صادق (≤ صفحتين) | 2 | قسم "ما أُنجز / ما لم يُنجز" | 1 + 4 |
| سلامة البيانات + لا مفاتيح | 2 | بيانات مصطنعة + `.gitignore` لـ`.env` + فحص قبل الرفع | 2 |
| الأثر قابل للقياس | 4 | سكربت تقييم على 100 حالة يطبع المقاييس الست | 4 + 2 |
| ملاءمة/قابلية الاستخدام | 3+3 | لهجة أردنية، JOD، مناطق أردنية، واجهة بسيطة | 4 + 1 |

**أسباب الاستبعاد التي يجب منعها:** نقص أي من المكوّنات الستة، التأخر، أدوات "مزيّفة بنتائج ثابتة" (لذلك: الـcourier API يحسب العروض من بيانات + وقت + منطقة، ولا يُرجع قيمة مكتوبة)، بيانات حقيقية، مفاتيح API في الكود، تغيير المشكلة.

## 3. المعمارية
```
Streamlit UI (عضو 4)
   │  إدخال طلب / عرض الخطة / Approve-Edit-Reject / حالة التنفيذ
   ▼
LangGraph Agent + Gemini (عضو 1)
   nodes: intake → planner(LLM يختار الأداة) → tools → validator → approval(interrupt)
          → revalidate → commit → monitor/recover
   │                 │                          │
   ▼                 ▼                          ▼
SQLite repository  Courier REST sandbox        Logic (حتمي)
(عضو 2)            FastAPI على :8001 (عضو 3)    validator/pricing/ranking/alternatives (عضو 3)
orders, stock,     /quotes /quotes/{id}         contribution, hard constraints, reason codes
slots, plans,      /tasks (حجز sandbox)
audit, outbox      + أحداث فشل قابلة للحقن
   │
   ▼
PDF تأكيد (outputs/) + audit_log
```

### هيكل المستودع
```
orderpilot/
  agent/        # عضو 1: graph.py, nodes.py, prompts.py, tools.py (مغلّفات الأدوات للـLLM)
  db/           # عضو 2: schema.sql, repository.py, reservations.py, audit.py, outbox.py
  data/         # عضو 2: generator.py (seed=42), fixtures/, cases/dev.jsonl, cases/heldout.jsonl
  courier_api/  # عضو 3: main.py (FastAPI), quotes.py, data/couriers.json
  logic/        # عضو 3: validator.py, pricing.py, ranking.py, alternatives.py
  ui/           # عضو 4: app.py (Streamlit)
  execution/    # عضو 2+1: pdf.py, commit.py
  contracts/    # الكل (يوم 1): models.py — Pydantic models مشتركة
  eval/         # عضو 4: run_eval.py, baseline_manual.md
  tests/        # pytest لكل وحدة
  README.md  TECHNICAL.md  DATA_SOURCE.md  .env.example  requirements.txt  run.ps1 / run.sh
```

### العقود المشتركة (تُثبَّت اليوم 9/12 قبل أي كود آخر) — `contracts/models.py`
- `OrderRequest{raw_text, items[{product_id, qty}], area, deadline, fee_cap, fulfillment: delivery|pickup, budget?}`
- `ResourceCheck{shortages[{ingredient_id, needed, available}], prep_minutes, feasible_slots[]}`
- `Quote{quote_id, courier, area, fee, eta, food_suitable, expires_at, version}`
- `Plan{order_id, version, items, slot, quote?, price, cost_breakdown, contribution, margin, delivery_window, explanation, alternatives[], reason_codes[], plan_hash}`
- `ValidationResult{feasible, violations[reason_code], contribution, ranked_options[]}`
- `CommitResult{status: committed|pending|failed, order_id, reservation_ids, pdf_path, courier_task_id?, audit_id}`
- قائمة reason codes موحّدة: `STOCK_SHORTAGE, NO_SLOT, QUOTE_EXPIRED, COURIER_UNAVAILABLE, NOT_FOOD_SAFE, FEE_CAP_EXCEEDED, LATE_ARRIVAL, LOW_MARGIN, NO_COVERAGE, NEEDS_CLARIFICATION, DUPLICATE`.

---

## 4. الجدول الزمني المضغوط (9 → 15 ديسمبر)
| اليوم | المرحلة (مطابقة لمراحل المقترح) | المخرَج الملموس نهاية اليوم |
|---|---|---|
| **أربعاء 9/12** | Foundation | مستودع Git + هيكل المجلدات + `contracts/models.py` + `schema.sql` + قائمة المناطق والمنتجات متفق عليها |
| **خميس 10/12** | Tools (بالتوازي) | DB + seed يعمل؛ courier API يرد على `/quotes`؛ validator مع اختبارات؛ واجهة بهيكل الصفحات؛ وكيل يستدعي أداة واحدة |
| **جمعة 11/12** | Tools ← Integrate | كل أداة مختبرة منفردة؛ الوكيل يستدعي الأدوات الحقيقية؛ **أول مسار كامل "طلب عادي" end-to-end (حتى لو خشن)** |
| **سبت 12/12** | Integrate | الموافقة (interrupt) + revalidate + commit + PDF + audit + idempotency؛ حالات: stale quote، نقص، pickup، رفض |
| **أحد 13/12** | Integrate → Validate | **تجميد الميزات مساءً.** الحالات الست تعمل؛ مولّد الـ300 حالة؛ سكربت التقييم |
| **اثنين 14/12** | Validate | تشغيل الـ100 held-out + إصلاحات؛ تجربة على جهاز نظيف من عضو لم يبنِ؛ README + TECHNICAL + DATA_SOURCE؛ **تسجيل الفيديو**؛ تدريب أسئلة الفحص |
| **ثلاثاء 15/12** | Submit | إصلاحات حرجة فقط صباحاً؛ فحص المفاتيح والبيانات؛ **تسليم قبل 6 م** |

**المسار الحرج (من المقترح):** validator + قاعدة البيانات → الموافقة والتنفيذ → الاختبارات. **إن تأخرنا:** نؤجل أي لوحات غير واجهة الموافقة وأي تكامل حي — **ولا نمسّ الشروط الأربعة للوكيل.**

**نقاط تزامن يومية:** اجتماع 15 دقيقة صباحاً (ماذا أنجزت / ما سأنجز / ما يعيقني) + دمج إلى `main` مساءً عبر PR يراجعه العضو 1.

---

## 5. توزيع المهام اليومي

### العضو 1 — AI Agent / Integration (LangGraph + Gemini)
- **9/12:** إنشاء المستودع والهيكل؛ قيادة كتابة `contracts/`؛ إعداد Gemini عبر `.env` (`GOOGLE_API_KEY`)؛ هيكل graph فارغ.
- **10/12:** State للـgraph (order, plan_version, tool_results, failures, approval)؛ عقدة intake تفهم اللهجة الأردنية وتستخرج الحقول أو تطلب توضيحاً؛ تغليف الأدوات كـtools للـLLM.
- **11/12:** Planner: الـLLM يقرر الأداة التالية بحسب الحالة الناقصة (يتخطى التوصيل عند pickup)؛ ربط الأدوات الحقيقية؛ أول مسار كامل.
- **12/12:** `interrupt` للموافقة على **نسخة خطة محددة** (hash)؛ approve → revalidate (حداثة العرض) → commit؛ edit → عودة للـplanner؛ reject → إغلاق؛ recovery: تشخيص الفشل وإعادة فحص المتأثر فقط؛ escalate عند عدم وجود خطة آمنة؛ تغيّر الشروط يتطلب قبول العميل.
- **13/12:** حالات الحدث (courier failure بعد الالتزام → recovery مع الإبقاء على الحجوزات)؛ مراجعة كل PRs؛ retries ومهلة لـGemini.
- **14–15/12:** اختبار كامل بعد الدمج؛ الوصف التقني (المعمارية، سبب اختيار Gemini، موضع الموافقة)؛ قيادة الفيديو.

### العضو 2 — Backend & Database
- **9/12:** `db/schema.sql` بالجداول:
  `products, ingredients, recipes(product_id, ingredient_id, qty_per_unit), stock(ingredient_id, on_hand, reserved, unit_cost), kitchen_slots(date, start, capacity_min, used_min), orders(id, customer_ref, status, version, area, deadline, fee_cap, fulfillment, idempotency_key UNIQUE), order_items, plans(order_id, version, payload_json, plan_hash, status: proposed|approved|rejected|stale|committed), approvals(plan_id, decision, decided_at), reservations(order_id, kind: stock|slot, ref_id, qty, status), audit_log(append-only: ts, actor, action, order_id, before, after), outbox(id, kind: pdf|courier_task, payload, status, attempts, idempotency_key)`.
  اتفاق مع العضو 3 على قائمة المناطق، ومع العضو 1 على أسماء دوال الـrepository.
- **10/12:** `repository.py`: `get_order_context(order_id)`، `create_or_amend_order(req)`، `check_resources(items, deadline) -> ResourceCheck` (احتياج المكونات من الوصفات مقابل `on_hand − reserved`، ودقائق المطبخ، والفترات الممكنة)، `save_plan / get_plan(version)`. أوامر `python -m db.init` و `python -m db.reset` للمحكّم.
- **11/12:** `data/generator.py` بـ`seed=42`: 20 منتجاً (كنافة، مقلوبة، منسف، ورق عنب، معمول…)، 40 مكوّناً بتكاليف بالدينار، 30 يوم سعة، تغليف وعمالة متغيرة لكل منتج. لا بيانات شخصية (`customer_ref = C-0001`).
- **12/12:** `reservations.py`: `commit_plan(plan_id, plan_hash, approval_id, idempotency_key)` داخل **معاملة واحدة** — يتحقق أن الخطة approved ونفس الـhash، ثم يعيد فحص المخزون/الفترة، ثم يحجز مرة واحدة فقط (تكرار المفتاح يُرجع النتيجة نفسها)؛ `release/amend` بحيث تبقى الحجوزات القديمة حتى يحل محلها تعديل موافَق عليه. `audit.py` + `outbox.py` (المهمة تبقى pending حتى تنجح؛ إعادة المحاولة بلا تكرار). `execution/pdf.py` لتوليد PDF التأكيد (بالتعاون مع العضو 1).
- **13/12:** مولّد الـ300 حالة (`cases/dev.jsonl` 200 و `cases/heldout.jsonl` 100) بمدخلات لهجة أردنية متنوعة + التسمية المتوقعة لكل حالة (ممكن/غير ممكن/تعافٍ/توضيح/رفض/مكرر) — **التسمية مستقلة قبل تشغيل الوكيل**. توزيع متوازن: عادية، نقص، مدخل غامض، عرض منتهٍ، مكرر، لا تغطية، تغيير قيود، رفض موافقة.
- **14/12:** pytest للـrepository (حجز ذري، idempotency، عدم تجاوز المخزون، rollback عند الفشل)؛ `DATA_SOURCE.md` (بيانات مصطنعة من الفريق، المولّد والـseed)؛ فحص عدم وجود مفاتيح أو بيانات حقيقية في المستودع.
- **التحضير للفحص:** أن تشرح: لماذا SQLite أداة خارجية حقيقية، كيف يمنع الحجز المزدوج، كيف يظهر الإجراء خارج المحادثة (السجل + PDF + audit).

### العضو 3 — Logistics & Business Logic
- **9/12:** تصميم بيانات المندوبين الوهميين (3–4 شركات: تغطية مناطق، رسوم أساسية + لكل كم/منطقة، ملاءمة للطعام، سعة) والاتفاق على `Quote`.
- **10/12:** `courier_api/main.py` (FastAPI على المنفذ 8001): `GET /quotes?area&ready_at&food=true` يحسب الرسوم والـETA والصلاحية (`expires_at`) ديناميكياً من البيانات والوقت؛ `GET /quotes/{id}` (refresh، قد يرجع expired/unavailable)؛ `POST /tasks` (حجز sandbox بـidempotency key)؛ `POST /admin/events` لحقن أعطال (مندوب غير متاح، عرض منتهٍ) للعرض والاختبار. 120 عرضاً في `couriers.json`.
- **11/12:** `logic/pricing.py` (المساهمة والهامش بالمعادلة أعلاه)؛ `logic/validator.py` (القيود الصلبة → reason codes)؛ `logic/ranking.py` (أقل رسوم ثم أبكر وصول)؛ pytest لكل منها.
- **12/12:** `logic/alternatives.py`: عند الفشل — مندوب آخر مناسب، فترة أخرى، استلام، تقليل الكمية، رسوم معدّلة (يتطلب قبول العميل، لا تخفيف صامت للقيود).
- **13/12:** إعادة سيناريو الكنافة/الزرقاء من المقترح حرفياً (A بـ1.80 ينتهي، B غير مناسب للطعام بـ1.50، C بـ2.50 يتجاوز السقف → pickup) كاختبار ثابت.
- **14/12:** اختبارات الحواف؛ قسم الأدوات الخارجية في الوصف التقني؛ تقدير التكلفة الشهرية (Gemini + استضافة محلية) بدل تقدير OpenAI في المقترح.

### العضو 4 — Frontend & Testing (Streamlit)
- **9/12:** wireframe للصفحات الثلاث والاتفاق على ما يُعرض من `Plan`.
- **10/12:** صفحة إدخال الطلب (نص حر باللهجة + أمثلة جاهزة بضغطة زر)؛ صفحة المخزون والفترات (قراءة من DB).
- **11/12:** عرض خطوات الوكيل لحظياً (أي أداة استُدعيت ولماذا) + نتائج التحليل.
- **12/12:** شاشة الموافقة: الأصناف، المخزون/الفترة، المندوب، السعر، التكلفة، الهامش، نافذة التسليم، الشرح، البدائل + أزرار **Approve / Edit / Reject**؛ شاشة حالة التنفيذ (committed/pending/failed + رابط PDF + رقم الطلب + task id).
- **13/12:** `eval/run_eval.py` يشغّل الحالات ويطبع المقاييس الست مع المقامات والإخفاقات؛ خط أساس يدوي (عضو يحل عيّنة يدوياً مع توقيت) كما يتطلب المقترح؛ لوحة سجل التدقيق.
- **14/12:** `README.md` (المتطلبات، التثبيت، `run.ps1`/`run.sh` يشغّل الـAPI والواجهة، المدخلات التجريبية، الحالة الموصى بتجربتها أولاً)؛ **تجربة التثبيت على جهاز نظيف**؛ تسجيل الفيديو (≤10 دقائق) مع العضو 1.

---

## 6. المكوّنات الستة الإلزامية للتسليم
| # | المكوّن | المسؤول | الموعد |
|---|---|---|---|
| 1 | نموذج يعمل (حزمة محلية + سكربت تشغيل) | 1 | 13/12 |
| 2 | رابط المستودع (صلاحية اطلاع للجنة إن كان خاصاً) | 1 | 15/12 |
| 3 | README بحالة تجريبية جاهزة | 4 | 14/12 |
| 4 | وصف تقني ≤ صفحتين (معمارية، أدوات، سبب Gemini، موضع الموافقة، ما أُنجز وما لم يُنجز، التكلفة الشهرية) | 1 + 3 | 14/12 |
| 5 | بيان مصدر البيانات (مصطنعة من الفريق) | 2 | 14/12 |
| 6 | فيديو ≤ 10 دقائق، تسجيل شاشة حقيقي يُظهر الموافقة | 4 + 1 | 14/12 |

**سيناريو الفيديو:** طلب الكنافة للزرقاء ← الوكيل يقسم ويستدعي الأدوات ← العرض ينتهي ← التعافي ← اقتراح pickup ← موافقة ← إظهار السجل في SQLite + فتح PDF + audit log؛ ثم لقطة قصيرة لنقص مخزون ورفض المالك.

## 7. المخاطر والخطة البديلة
- **انقطاع الإنترنت/تعطّل Gemini في الفحص:** retries + مهلة + رسالة خطأ واضحة (لا crash)؛ الفيديو جاهز كنسخة احتياطية؛ أداة الـcourier محلية فلا تتأثر.
- **"أدوات مزيفة":** كل نتيجة تُحسب من البيانات/الوقت/المنطقة؛ لا قيم مثبتة في الكود.
- **"يعمل على جهاز واحد فقط":** `requirements.txt` بإصدارات مثبتة، مسارات نسبية، `db.reset` ينشئ كل شيء، اختبار على جهاز نظيف 14/12.
- **المفاتيح:** `.env` في `.gitignore`، `.env.example` فقط في المستودع.
- **مدخل جديد غير مجرّب:** طلب توضيح عند الغموض بدل التخمين؛ تدريب على الـ100 held-out.
- **تأخر عضو:** العضو 1 يعيد توزيع العمل في اجتماع الصباح؛ قطع النطاق يبدأ من اللوحات الإضافية لا من الشروط الأربعة.

## 8. التحقق قبل التسليم (قائمة الدليل §7)
1. عضو لم يبنِ النظام يشغّله من README فقط على جهازه. 2. المستودع وصلاحياته. 3. README بحالة جاهزة. 4. الوصف ≤ صفحتين ويذكر ما لم يُنجز. 5. لا بيانات حقيقية. 6. الفيديو ≤ 10 دقائق ويُظهر الموافقة. 7. المشكلة والمسار مطابقان للمرحلة الأولى. 8. الفريق جاهز لمدخل جديد.
**اختبار تقني:** `pytest` يمر بالكامل؛ تشغيل الحالات الست يدوياً من الواجهة؛ `run_eval.py` على 100 حالة: صفر التزامات غير مصرّح بها/مكررة/غير ممكنة.
