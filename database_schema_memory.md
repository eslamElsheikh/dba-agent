# DATABASE SCHEMA — Agent Memory Document
# Format: Optimized for OpenClaw + Qwen agent injection
# Language: Bilingual (Arabic descriptions preserved, English structure)

---

## OVERVIEW

This database is a **Water Utility Billing & Collection System** (نظام تحصيل وقراءة عدادات المياه).
Core flow: Oracle computes bills → pulled to SQL Server → collectors use handheld devices (HH) → readings/payments synced back to Oracle.

---

## TABLES & COLUMNS

### 1. STATIONS — جدول الفروع
> الفروع (المناطق الجغرافية)

| Column | Type | Key | Description |
|---|---|---|---|
| STATION_NO | int | PK | رقم الفرع |
| DESCRIPTION | nvarchar | — | اسم الفرع |

---

### 2. EMP — جدول المحصلين
> بيانات الموظفين / المحصلين

| Column | Type | Key | Description |
|---|---|---|---|
| BRANCH_ID | int | PK | رقم الفرع |
| ID | int | PK | رقم المحصل |
| FULL_NAME | nvarchar | — | اسم المحصل |
| DEVICE_ID | nvarchar | FK→DEVICES | id الوحده المحموله |
| CASHER | bit | — | 1 = محصل مكتب |

---

### 3. DEVICES — الوحدات المحمولة مع المحصلين
> الأجهزة المحمولة (Handheld Units) اللي مع المحصلين

| Column | Type | Key | Description |
|---|---|---|---|
| DEVICE_ID | nvarchar | PK | كود الوحده |
| SW_VERSION | nvarchar | — | اصدار الوحده |

---

### 4. METER_WALKS — جدول المسارات
> المسارات الجغرافية المخصصة للمحصلين

| Column | Type | Key | Description |
|---|---|---|---|
| STATION_NO | int | PK, FK→STATIONS | رقم الفرع |
| BILLGROUP | nvarchar | PK | رقم المجموعه |
| BOOK_NO | nvarchar | PK | رقم المسار (الكتاب) |
| WALK_NO | nvarchar | PK | رقم المشوار |
| DESCRIBE | nvarchar | — | وصف المسار |
| ASSIGNED_TO_HH | int | FK→EMP.ID | رقم المحصل المسؤول عن المنطقه |
| WALK_ID | bigint | — | معرف داخلي للمسار |

---

### 5. HH_BCYC — جدول الدورات (المسارات × الدورة)
> أهم جدول للتحكم في الدورات — يتيح قفل/فتح التحصيل والقراءة لكل مسار

| Column | Type | Key | Description |
|---|---|---|---|
| STATION_NO | int | PK, FK→STATIONS | رقم الفرع |
| BILLGROUP | nvarchar | PK | رقم المجموعه |
| BOOK_NO | nvarchar | PK | رقم المسار |
| WALK_NO | nvarchar | PK | رقم المشوار |
| CYCLE_ID | int | PK | رقم الدوره |
| IS_COLLECTION | bit | — | هل التحصيل مفعّل |
| IS_READING | bit | — | هل القراءة مفعّلة |
| BILNG_DATE | date | — | تاريخ الاصدار |
| ISCYCLE_COMPLETED_C | int | — | 0=الدورة مفتوحة للتحصيل / 1=مغلقة |
| ISCYCLE_COMPLETED_R | int | — | حالة إغلاق دورة القراءة |
| IS_ALLOWED_C | bit | — | مسموح بالتحصيل |
| IS_ALLOWED_R | bit | — | مسموح بالقراءات |
| EMPID_C | int | FK→EMP.ID | رقم محصل التحصيل |
| EMPID_R | int | FK→EMP.ID | رقم محصل القراءة |
| DEVICEID_C | nvarchar | FK→DEVICES | جهاز التحصيل |
| DEVICEID_R | nvarchar | FK→DEVICES | جهاز القراءة |
| COUNT_C | int | — | عدد الفواتير للتحصيل |
| COUNT_R | int | — | عدد القراءات |
| COLLECTED_AMOUNT | float | — | إجمالي المحصّل |
| COLLECTED_COUNT | int | — | عدد الفواتير المحصّلة |
| READED_COUNT | int | — | عدد القراءات المنفذة |
| ISCLOSED_INDEVICE_C | bit | — | غلق التحصيل على الوحدة المحمولة |
| ISCLOSED_INDEVICE_R | bit | — | غلق القراءات على الوحدة المحمولة |
| ALLOW_FAWRY | int | — | السماح لتجار فوري بالتحصيل |
| BDB_CDB_C | int | — | سحب التحصيل من Oracle→SQL Server |
| BDB_CDB_R | int | — | سحب القراءة من Oracle→SQL Server |
| CDB_HH_R | int | — | سحب القراءات من SQL→الوحدة المحمولة |
| CDB_HH_C | int | — | سحب التحصيل من SQL→الوحدة المحمولة |
| CDB_BDB_R | int | — | ترحيل القراءات SQL→Oracle |
| CDB_BDB_C | int | — | ترحيل التحصيل SQL→Oracle |
| CL_BLNCE | float | — | الرصيد الختامي |

---

### 6. HAND_MH_ST — البيانات الرئيسية للفاتورة
> جدول الفواتير الرئيسي — يُحضر من Oracle ويُحدَّث بقراءات وتحصيلات المحصلين

| Column | Type | Key | Description |
|---|---|---|---|
| CUSTKEY | nvarchar | PK | رقم الحساب |
| CYCLE_ID | int | PK | رقم الدورة |
| STATION_NO | int | FK→STATIONS | رقم الفرع |
| EMPID_C | int | FK→EMP.ID | رقم محصل التحصيل |
| EMPID_R | int | FK→EMP.ID | رقم محصل القراءة |
| READING_DEVICEID | nvarchar | FK→DEVICES | الجهاز الذي أدخل القراءة |
| COLLECTION_DEVICEID | nvarchar | FK→DEVICES | الجهاز الذي نفّذ التحصيل |
| BILLGROUP | nvarchar | FK→HH_BCYC | رقم المجموعة |
| BOOK_NO_C | nvarchar | — | رقم الكتاب (تحصيل) |
| WALK_NO_C | nvarchar | — | رقم المشوار (تحصيل) |
| BOOK_NO_R | nvarchar | — | رقم الكتاب (قراءة) |
| WALK_NO_R | nvarchar | — | رقم المشوار (قراءة) |
| BILNG_DATE | date | — | تاريخ الإصدار |
| tent_name | nvarchar | — | اسم العميل |
| c_type | nvarchar | — | كود النشاط |
| description | nvarchar | — | اسم النشاط |
| meter_type | nvarchar | — | نوع العداد (null = بدون عداد) |
| meter_ref | nvarchar | — | مرجع العداد |
| ua_adress1 | nvarchar | — | العنوان |
| prop_ref | nvarchar | — | مرجع العقار |
| cr_reading | float | — | القراءة الحالية (يدخلها المحصل) |
| pr_read1 | float | — | القراءة السابقة |
| consump | float | — | الاستهلاك |
| op_status | int | — | 0 = العداد معطّل |
| delivery_st | int | — | 1 = الفاتورة مدفوعة |
| payment_no | nvarchar | — | رقم الدفع |
| ctypegrp_id | nvarchar | — | كود النشاط الفرعي |
| no_units | int | — | عدد الوحدات |
| serv_aloc | nvarchar | — | 0=مخدوم بالصرف / -1=غير مخدوم |
| IS_READING_ROW | int | — | مفتوح للقراءات |
| IS_COLLECTION_ROW | int | — | مفتوح للتحصيل |
| IS_LOCKED_C | bit | — | مقفول تحصيل |
| IS_LOCKED_R | bit | — | مقفول قراءة |
| AMOUNT_COLLECTED | float | — | المبلغ الذي تم تحصيله |
| DUE_AMOUNT | float | — | القيمة المستحقة (الفاتورة) |
| READ_METHOD | nvarchar | — | كود القراءة (hh = وحدة محمولة) |
| IS_ESTIM_READING | bit | — | 0 = القراءة تقديرية |
| PROPERTY_ID | bigint | — | id العقار |
| CONNECTION_ID | bigint | — | id التوصيلة |
| METER_ID | bigint | — | id العداد |
| CONN_STATUS | int | — | 1أو2=متصل بعداد / غير ذلك=بدون عداد |
| SERIAL_NO | nvarchar | — | رقم البرونز |

---

### 7. BILL_ITEMS — بنود الفاتورة
> تفصيل بنود كل فاتورة (المبالغ المختلفة)

| Column | Type | Key | Description |
|---|---|---|---|
| CUSTKEY | nvarchar | PK, FK→HAND_MH_ST | رقم الحساب |
| CYCLE_ID | int | PK, FK→HAND_MH_ST | رقم الدورة |
| STATION_NO | int | FK→STATIONS | رقم الفرع |
| OP_BLNCE | float | — | الرصيد الافتتاحي |
| CL_BLNCE | float | — | الرصيد الختامي |
| CUR_PAYMNTS | float | — | المدفوعات الحالية |
| WATER_AMT | float | — | قيمة المياه |
| SEWER_AMT | float | — | قيمة الصرف الصحي |
| BASIC_AMT | float | — | استدامة |
| TAX_AMT | float | — | ضرائب |
| INSTALLS_AMT | float | — | أقساط |
| TAKAFUL_AMT | float | — | قيمة التراكم |
| TANZEEM_AMT | float | — | جهاز تنظيمي |
| AGREEM_AMT | float | — | اتفاقيات |
| ROUND_AMT | float | — | فرق تقريب |
| RECALC_ID | bigint | — | معرف إعادة الحساب |

---

### 8. BILL_CTYPES — بنود الفاتورة حسب نوع النشاط
> تفصيل بنود الفاتورة مقسّمة على كل نوع نشاط (سكني، تجاري، إلخ)
> ⚠️ لو عايز اسم النشاط: اربطه بـ CTG_CONSUMPTIONTYPES على ctype_id/description

| Column | Type | Key | Description |
|---|---|---|---|
| CUSTKEY | varchar | PK, FK→HAND_MH_ST | رقم الحساب |
| CYCLE_ID | int | PK, FK→HAND_MH_ST | رقم الدورة |
| C_TYPE | varchar | PK | نوع النشاط (كود) |
| PAYMENT_NO | varchar | — | رقم الدفع |
| WATER_AMT | float | — | قيمة المياه |
| SEWER_AMT | float | — | قيمة الصرف |
| BASIC_AMT | float | — | استدامة |
| TAX_AMT | float | — | ضرائب |
| INSTALLS_AMT | float | — | أقساط |
| TAKAFUL_AMT | float | — | قيمة التراكم |
| TANZEEM_AMT | float | — | جهاز تنظيمي |
| AGREEM_AMT | float | — | اتفاقيات |
| ROUND_AMT | float | — | فرق تقريب |
| NO_UNITS | int | — | عدد الوحدات |
| CONSUMP | float | — | الاستهلاك |

---

### 9. RECEIPTS — جدول التحصيلات (الإيصالات)
> كل عملية دفع مسجّلة هنا

| Column | Type | Key | Description |
|---|---|---|---|
| RECEIPT_NO | nvarchar | PK | رقم الإيصال |
| CUSTKEY | nvarchar | FK→HAND_MH_ST | رقم الحساب |
| CYCLE_ID | int | FK→HAND_MH_ST | رقم الدورة |
| PAYMENT_NO | nvarchar | — | رقم الدفع |
| AMOUNT | float | — | قيمة الفاتورة |
| COLLECTION_DATE | datetime | — | تاريخ التحصيل |
| COLLECTION_TYPE | int | — | 0=كاش / 1=فيزا / 3=شيك |
| CANCELLED | bit | — | 0=مدفوعة / 1=ملغاة |
| CANCELLED_BY | nvarchar | — | اليوزر الذي ألغى |
| CANCELLED_DATE | datetime | — | تاريخ الإلغاء |
| IS_POSTED | bit | — | 1=تم التوريد في الخزنة |
| EMP_ID | int | FK→EMP.ID | رقم المحصل |
| STATION_NO | int | FK→STATIONS | رقم الفرع |
| BILLGROUP | nvarchar | — | رقم المجموعة |
| BOOK_NO | nvarchar | — | رقم الكتاب |
| WALK_NO | nvarchar | — | رقم المشوار |
| BILNG_DATE | date | — | تاريخ الإصدار |
| IS_FAWRY_POS | bit | — | 1=تحصيل عبر فوري |
| TRANS_ID | nvarchar | — | رقم معاملة فوري |
| CANCELLED_AMOUNT | float | — | قيمة الإلغاء |

---

## RELATIONSHIPS MAP

```
STATIONS (STATION_NO)
    ├──< METER_WALKS.STATION_NO
    ├──< HH_BCYC.STATION_NO
    ├──< HAND_MH_ST.STATION_NO
    ├──< BILL_ITEMS.STATION_NO
    └──< RECEIPTS.STATION_NO

DEVICES (DEVICE_ID)
    ├──< EMP.DEVICE_ID
    ├──< HH_BCYC.DEVICEID_C / DEVICEID_R
    └──< HAND_MH_ST.READING_DEVICEID / COLLECTION_DEVICEID

EMP (ID)
    ├──< METER_WALKS.ASSIGNED_TO_HH
    ├──< HH_BCYC.EMPID_C / EMPID_R
    ├──< HAND_MH_ST.EMPID_C / EMPID_R
    └──< RECEIPTS.EMP_ID

METER_WALKS (STATION_NO + BILLGROUP + BOOK_NO + WALK_NO)
    └──< HH_BCYC (STATION_NO + BILLGROUP + BOOK_NO + WALK_NO + CYCLE_ID)

HH_BCYC (STATION_NO + BILLGROUP + BOOK_NO + WALK_NO + CYCLE_ID)
    └──< HAND_MH_ST (via BILLGROUP + CYCLE_ID + STATION_NO)

HAND_MH_ST (CUSTKEY + CYCLE_ID)
    ├──< BILL_ITEMS (CUSTKEY + CYCLE_ID)
    ├──< BILL_CTYPES (CUSTKEY + CYCLE_ID)
    └──< RECEIPTS (CUSTKEY + CYCLE_ID)
```

---

## KEY BUSINESS RULES (للـ Agent)

1. **الدورة (CYCLE_ID)**: وحدة الفوترة الزمنية — كل العمليات مرتبطة بدورة.
2. **CUSTKEY**: المفتاح الأساسي للعميل (رقم الحساب) — يربط كل جداول الفواتير والتحصيل.
3. **قفل/فتح التحصيل**: يتحكم فيه `HH_BCYC.ISCYCLE_COMPLETED_C` و `IS_ALLOWED_C`.
4. **تدفق البيانات**: Oracle (BDB) → SQL Server (CDB) → Handheld Device (HH) → SQL Server → Oracle.
5. **القراءة التقديرية**: `HAND_MH_ST.IS_ESTIM_READING = 0` تعني قراءة تقديرية (وليس فعلية).
6. **نوع النشاط**: `C_TYPE` / `c_type` — لو محتاج الاسم اربطه بـ `CTG_CONSUMPTIONTYPES.description`.
7. **الفاتورة الملغاة**: `RECEIPTS.CANCELLED = 1`.
8. **التحصيل عبر فوري**: `RECEIPTS.IS_FAWRY_POS = 1`.
9. **العداد المعطّل**: `HAND_MH_ST.op_status = 0`.
10. **محصل المكتب**: `EMP.CASHER = 1`.

---

## COMMON JOIN PATTERNS

```sql
-- عميل مع فاتورته وبنودها
SELECT h.*, b.*
FROM HAND_MH_ST h
JOIN BILL_ITEMS b ON h.CUSTKEY = b.CUSTKEY AND h.CYCLE_ID = b.CYCLE_ID

-- محصل مع مساراته
SELECT e.FULL_NAME, m.STATION_NO, m.BILLGROUP, m.BOOK_NO
FROM EMP e
JOIN METER_WALKS m ON e.ID = m.ASSIGNED_TO_HH

-- إيصالات مع بيانات العميل
SELECT r.RECEIPT_NO, r.AMOUNT, r.COLLECTION_DATE, h.tent_name
FROM RECEIPTS r
JOIN HAND_MH_ST h ON r.CUSTKEY = h.CUSTKEY AND r.CYCLE_ID = h.CYCLE_ID

-- حالة دورة مسار معين
SELECT hb.*, mw.DESCRIBE, e.FULL_NAME
FROM HH_BCYC hb
JOIN METER_WALKS mw ON hb.STATION_NO=mw.STATION_NO AND hb.BILLGROUP=mw.BILLGROUP
                    AND hb.BOOK_NO=mw.BOOK_NO AND hb.WALK_NO=mw.WALK_NO
JOIN EMP e ON hb.EMPID_C = e.ID

-- فروع مع أسمائها
SELECT h.*, s.DESCRIPTION as branch_name
FROM HAND_MH_ST h
JOIN STATIONS s ON h.STATION_NO = s.STATION_NO



--- الفواتير المحصله
select * 
from VWRECEIPTS vr
where     (vr.cancelled IS NULL OR vr.cancelled <> 1)  
          AND (vr.DEPOSIT_ID IS NULL OR vr.DEPOSIT_ID <> -1)  
--- اجمالي قيمه الفواتير الغير مسدده ع العميل مديونيه (لتاريخ معين bing_Date)

   SELECT H.CUSTKEY,  
        h.BILNG_DATE,  
        SUM(ISNULL(cast(DUE_AMOUNT as decimal(10, 2)), 0)) AS AMT  
    FROM HAND_MH_ST H  
        
      AND NOT EXISTS (  
            SELECT 1  
            FROM VWRECEIPTS VR  
            WHERE H.CUSTKEY = VR.CUSTKEY  
              AND H.CYCLE_ID = VR.CYCLE_ID  
              AND (VR.cancelled IS NULL OR VR.cancelled <> 1)  
        )  
    GROUP BY H.CUSTKEY, h.bilng_Date 

```
