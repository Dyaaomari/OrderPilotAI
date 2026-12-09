# دليل واجهة الـBackend للفريق (العضو 2)

كل الدوال تأخذ اتصالاً بقاعدة البيانات: `conn = db.connection.connect()`.
لإنشاء القاعدة أو إعادتها: `python -m db.reset`.
الأنواع المستخدمة (`OrderRequest`, `Plan`, ...) موجودة في `contracts/models.py`.

## أدوات القراءة: `db/repository.py`
| الدالة | ماذا تُرجع | من يستخدمها |
|---|---|---|
| `check_resources(conn, items, ready_by, now=None)` | `ResourceCheck`: النقص في المكونات، دقائق التحضير، الفترات الممكنة مع `ready_at` (الأبكر أولاً) | 1 (أداة Resource check) |
| `order_cost_inputs(conn, items)` | الإيراد وتكلفة المكونات والتغليف والعمالة (JOD) | 3 (حساب المساهمة) |
| `find_product(conn, text)` / `list_aliases(conn)` | رقم المنتج من اسمه بالعامية أو العربي أو الإنجليزي | 1 (فهم الطلب) |
| `list_products`, `get_recipe`, `get_stock`, `list_slots` | القائمة، الوصفات، المخزون (مع المتوفر)، فترات المطبخ | 4 (العرض) |

**مهم:** `ready_by` هو وقت **جاهزية الطعام**. في التوصيل يطرح العضو 3 وقت المشوار من موعد الزبون، وفي الاستلام هو موعد الزبون نفسه.

## الطلبات والخطط والموافقة: `db/orders.py`
1. `create_order(conn, req, idempotency_key)` ← `(order_id, created)`. المفتاح نفسه يُرجع الطلب نفسه ولا يكرّره.
2. `save_plan(conn, plan)` ← `(plan_id, plan)`. يحسب `plan_hash` ويجعل حالة الطلب `awaiting_approval`. استخدم `next_plan_version(conn, order_id)` لرقم النسخة.
3. `record_decision(conn, ApprovalDecision(...))`: يُرفض إذا كان `plan_hash` غير مطابق للنسخة المحفوظة (`ApprovalMismatch`).
4. `amend_order(conn, order_id, req)`: للتعديل. الحجوزات القديمة تبقى حتى تُعتمد نسخة جديدة وتُنفَّذ.
5. `get_order_context(conn, order_id)`: الطلب + آخر خطة + الحجوزات الفعالة (أداة Order context).
6. `mark_plan_stale(conn, order_id, version, reasons)`: إذا فشل التحقق بعد الموافقة.

## التنفيذ: `execution/commit.py`
```python
result = execute_approved_plan(conn, order_id, version, plan_hash,
                               idempotency_key=f"{order_id}-v{version}",
                               handlers={"courier_task": courier_handler})
```
- يرفض التنفيذ بدون موافقة مسجلة على **نفس** الـhash، **فالموافقة مفروضة في الكود**.
- يعيد فحص المخزون والفترة وصلاحية العرض. إذا تغيّر شيء: `status="failed"` + الخطة `stale` ← أعد التخطيط واطلب موافقة جديدة.
- يحجز كل شيء في معاملة واحدة، ثم ينشئ ملف PDF ومهمة التوصيل عبر الـoutbox.
- `status`: `committed` | `pending` (مهمة فشلت وستُعاد، ولا تُعرض كنجاح أبداً) | `duplicate` | `failed`.
- إعادة محاولة المهام المعلقة: `db.outbox.process_outbox(conn, handlers, order_id)`.

**عقد `courier_handler` (العضو 3/1):** دالة تستقبل `payload` (فيه `idempotency_key`, `quote`, `area`, `ready_at`, `items`...) وترسل `POST /tasks` بنفس المفتاح، وتُرجع `{"task_id": "..."}`. إذا رمت استثناءً تبقى المهمة `pending`.

## تحديث المخزون من صاحب المطبخ: `db/admin.py`
`set_on_hand(conn, ingredient_id, on_hand, note=...)`: للواجهة (العضو 4) ولتطبيق خطوة `stock_update` في حالات الاختبار. يُسجَّل في السجل، ولا يقبل كمية أقل من المحجوز.

## حالات الاختبار: `data/cases/`
300 حالة (200 تطوير + 100 للتقييم النهائي) مع النتيجة المتوقعة لكل حالة. طريقة إعادة تشغيلها في [data/cases/README.md](../data/cases/README.md).
**للعضو 3:** الـsandbox يحتاج أن يقبل عروضاً معدّة مسبقاً لكل منطقة (`courier_quotes`)، وحدثَي `quote_expires` و`courier_unavailable`.
**للعضو 1:** الوكيل يحتاج أن يقبل وقتاً مجمَّداً (`now`) أثناء التقييم.

## السجل: `db/audit.py`
`list_events(conn, order_id)`: كل ما حدث للطلب، الأحدث أولاً (للعرض في الواجهة). الجدول لا يقبل تعديلاً ولا حذفاً.
