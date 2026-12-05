"""SQLAlchemy ORM 模型 —— 严格对应开发文档第四章 Schema（含少量实现必需的补充列）。"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, relationship


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return date.today().isoformat()


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------- 用户与权限
class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    username = Column(String, unique=True, nullable=False)
    full_name = Column(String)  # 姓名（界面优先展示，账号仅用于登录/审计）
    password_hash = Column(String, nullable=False)
    role = Column(String, nullable=False, default="sales")
    data_scope = Column(String, default="self")
    must_change_password = Column(Integer, default=0)
    session_version = Column(Integer, default=1)
    totp_enabled = Column(Integer, default=0)
    totp_secret = Column(String)
    mobile = Column(String)  # 手机号（外网短信验证用；未绑定则外网登录被拒）
    is_active = Column(Integer, default=1)
    last_login_at = Column(String)
    created_at = Column(String, nullable=False, default=now_iso)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<User {self.id} {self.username} {self.role}>"

    @property
    def display_name(self) -> str:
        """界面展示名：优先姓名，未填则回落到登录账号。"""
        return (self.full_name or "").strip() or self.username

    @property
    def name_with_account(self) -> str:
        """姓名（账号）——需要同时看清是谁和用哪个账号登录时使用。"""
        name = (self.full_name or "").strip()
        return f"{name}（{self.username}）" if name and name != self.username else self.username


class AuditLog(Base):
    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    username = Column(String)  # 冗余保存，用户删除后仍可追溯
    action = Column(String, nullable=False)
    table_name = Column(String)
    record_id = Column(Integer)
    old_val = Column(Text)
    new_val = Column(Text)
    ip = Column(String)
    created_at = Column(String, nullable=False, default=now_iso)


class CustomerShare(Base):
    __tablename__ = "customer_shares"

    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    granted_by = Column(Integer, ForeignKey("users.id"))
    granted_at = Column(String, nullable=False, default=now_iso)


# ------------------------------------------------------------ 楼盘与房号
class Project(Base):
    __tablename__ = "projects"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    city = Column(String)
    district = Column(String)
    address = Column(String)
    developer = Column(String)
    delivery_date = Column(String)
    total_units = Column(Integer)
    notes = Column(Text)
    created_at = Column(String, default=now_iso)

    rooms = relationship("Room", back_populates="project", cascade="all, delete-orphan")
    buildings = relationship("Building", back_populates="project", cascade="all, delete-orphan")

    @property
    def label(self) -> str:
        """选择器里的展示名：楼盘名称-城市-区县（防止同名楼盘混淆）。"""
        return "-".join(p for p in (self.name, self.city, self.district) if p)


# 单元只允许从固定下拉中选择：1单元 ~ 9单元（空 = 该楼栋无单元概念，如自建/独栋）
UNIT_OPTIONS = [f"{i}单元" for i in range(1, 10)]

# 意向产品：固定白名单（多选），不允许自由输入
PRODUCT_OPTIONS = ["锅炉", "空调", "暖气片", "地暖", "明装", "改造", "水机", "新风", "净水"]

# 客户状态：库内保留英文编码（兼容历史数据），界面统一展示中文
CUSTOMER_STATUS_LABELS = {
    "active": "跟进中",
    "won": "已成交",
    "paused": "暂停跟进",
    "lost": "已流失",
}


# 成本费用项目（固定白名单）：材料成本需关联供应商，施工费用需关联安装师傅
COST_CATEGORIES = ["材料成本", "施工费用", "介绍费", "物流成本", "售后成本", "其他"]
# 需要额外关联对象的费用项目
COST_NEEDS_SUPPLIER = "材料成本"
COST_NEEDS_INSTALLER = "施工费用"


def encode_products(values) -> str | None:
    """多选值 → '|A|B|' 存储（两侧带分隔符，可用 LIKE '%|A|%' 精确匹配，避免子串误命中）。"""
    clean = [v for v in dict.fromkeys(values or []) if v in PRODUCT_OPTIONS]
    return "|" + "|".join(clean) + "|" if clean else None


def decode_products(raw: str | None) -> list[str]:
    return [p for p in (raw or "").split("|") if p]


class Room(Base):
    __tablename__ = "rooms"
    __table_args__ = (UniqueConstraint("project_id", "building", "unit", "room_no", name="uq_room"),)

    id = Column(Integer, primary_key=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False)
    building = Column(String, nullable=False)
    unit = Column(String)
    room_no = Column(String, nullable=False)
    floor = Column(Integer)
    area = Column(Float)
    layout = Column(String)
    delivery_date = Column(String)
    created_at = Column(String, default=now_iso)

    project = relationship("Project", back_populates="rooms")

    @property
    def label(self) -> str:
        return "-".join(p for p in (self.building, self.unit, self.room_no) if p)

    @property
    def building_alnum(self) -> str:
        """楼栋号的字母 + 数字部分（去掉中文），用于房号简称。"""
        return "".join(ch for ch in (self.building or "") if ch.isascii() and ch.isalnum())

    @property
    def short_label(self) -> str:
        """房号简称（不含小区名）：楼栋字母数字#房号。"""
        b = self.building_alnum
        return f"{b}#{self.room_no}" if b else (self.room_no or "")


class Building(Base):
    """楼栋标准化字典：按楼盘预录、去重，房号表单从这里下拉选择，避免自由填写不一致。"""

    __tablename__ = "buildings"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_building"),)

    id = Column(Integer, primary_key=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False)
    name = Column(String, nullable=False)
    created_at = Column(String, default=now_iso)

    project = relationship("Project", back_populates="buildings")


class Customer(Base):
    __tablename__ = "customers"

    id = Column(Integer, primary_key=True)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    name = Column(String, nullable=False)
    type = Column(String)  # 家装 / 工程 / 经销商 …
    phone = Column(String, index=True)  # 客户手机号（客户级，与联系人电话分开）
    wechat = Column(String)
    products = Column(String)  # 意向产品多选，编码为 "|锅炉|地暖|" 便于精确匹配
    industry = Column(String)  # 已不再在表单采集，保留列以兼容 FTS/历史数据
    source = Column(String)  # 渠道来源
    level = Column(String)  # A/B/C
    status = Column(String, default="active")
    room_id = Column(Integer, ForeignKey("rooms.id"))
    decor_stage = Column(String)  # 同上：保留列，表单已移除
    is_showroom = Column(Integer, default=0)
    address = Column(String)
    locked = Column(Integer, default=0)  # 锁定：任一合同「前期施工」完工后自动置 1，管理员可手动解锁；新客户默认 0
    notes = Column(Text)
    created_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(String, nullable=False, default=now_iso)
    updated_at = Column(String, nullable=False, default=now_iso, onupdate=now_iso)

    room = relationship("Room")
    owner = relationship("User", foreign_keys=[owner_id])
    contacts = relationship("Contact", back_populates="customer", cascade="all, delete-orphan")
    contracts = relationship("Contract", back_populates="customer", cascade="all, delete-orphan")
    tasks = relationship("Task", back_populates="customer", cascade="all, delete-orphan")
    photos = relationship("Photo", back_populates="customer", cascade="all, delete-orphan")

    @property
    def room_label(self) -> str:
        if not self.room:
            return ""
        return f"{self.room.project.name if self.room.project else ''} {self.room.label}"

    @property
    def room_label_short(self) -> str:
        """房号简称：小区名 + 楼栋字母数字#房号（去掉中文楼栋名与单元），便于手机查看。"""
        if not self.room:
            return ""
        pname = self.room.project.name if self.room.project else ""
        return f"{pname}{self.room.short_label}"

    @property
    def product_list(self) -> list[str]:
        return decode_products(self.products)

    @property
    def primary_contact(self) -> "Contact | None":
        for c in self.contacts:
            if c.is_primary:
                return c
        return self.contacts[0] if self.contacts else None


class Contact(Base):
    __tablename__ = "contacts"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), nullable=False)
    name = Column(String, nullable=False)
    title = Column(String)
    phone = Column(String)
    wechat = Column(String)
    email = Column(String)
    is_primary = Column(Integer, default=0)
    birthday = Column(String)
    created_at = Column(String, nullable=False, default=now_iso)

    customer = relationship("Customer", back_populates="contacts")


# ------------------------------------------------------------ 合同与收款
class Contract(Base):
    __tablename__ = "contracts"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customers.id"), nullable=False)
    no = Column(String, unique=True)
    sign_date = Column(String, nullable=False)
    total_amount = Column(Float, nullable=False, default=0)
    product_type = Column(String)  # 产品类型（单选，PRODUCT_OPTIONS 白名单）
    discount = Column(Float, default=0)  # 已不在表单采集，保留列以兼容历史数据
    status = Column(String, default="active")
    # 结算标记：与 status 正交（status 表示业务流转，settled 表示财务关账）
    settled = Column(Integer, default=0)
    settled_at = Column(String)
    settled_by = Column(Integer)  # 执行结算的用户 id，仅记录
    notes = Column(Text)
    created_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(String, default=now_iso)

    @property
    def is_settled(self) -> bool:
        """模板与逻辑统一用这个属性判断，避免 None 被判成假以外的情况。"""
        return bool(self.settled)

    customer = relationship("Customer", back_populates="contracts")
    items = relationship("ContractItem", back_populates="contract", cascade="all, delete-orphan")
    plans = relationship("PaymentPlan", back_populates="contract", cascade="all, delete-orphan")
    costs = relationship(
        "ContractCost",
        back_populates="contract",
        cascade="all, delete-orphan",
        order_by="ContractCost.id",
    )
    payments = relationship("Payment", back_populates="contract", cascade="all, delete-orphan")
    change_orders = relationship("ChangeOrder", back_populates="contract", cascade="all, delete-orphan")
    tasks = relationship("Task", back_populates="contract", cascade="all, delete-orphan")


class ContractItem(Base):
    __tablename__ = "contract_items"

    id = Column(Integer, primary_key=True)
    contract_id = Column(Integer, ForeignKey("contracts.id", ondelete="CASCADE"))
    product_name = Column(String, nullable=False)
    spec = Column(String)
    qty = Column(Float, default=0)
    unit = Column(String)
    unit_price = Column(Float, default=0)
    amount = Column(Float, default=0)
    notes = Column(Text)

    contract = relationship("Contract", back_populates="items")


class PaymentPlan(Base):
    __tablename__ = "payment_plans"

    id = Column(Integer, primary_key=True)
    contract_id = Column(Integer, ForeignKey("contracts.id", ondelete="CASCADE"))
    label = Column(String, nullable=False)
    amount = Column(Float, nullable=False)
    due_date = Column(String)
    sort_order = Column(Integer, default=0)
    status = Column(String, default="pending")
    paid_amount = Column(Float, default=0)  # 由收款分摊计算结果写入，便于列表展示
    remark = Column(String)

    contract = relationship("Contract", back_populates="plans")


class Payment(Base):
    __tablename__ = "payments"

    id = Column(Integer, primary_key=True)
    contract_id = Column(Integer, ForeignKey("contracts.id", ondelete="CASCADE"))
    amount = Column(Float, nullable=False)
    paid_at = Column(String, nullable=False)
    method = Column(String)
    voucher_no = Column(String)
    received_by = Column(Integer, ForeignKey("users.id"))
    remark = Column(Text)
    created_at = Column(String, default=now_iso)

    contract = relationship("Contract", back_populates="payments")


class Supplier(Base):
    """供应商：材料成本必须关联到一个供应商。"""

    __tablename__ = "suppliers"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False, unique=True)
    contact = Column(String)  # 联系人
    phone = Column(String)
    notes = Column(Text)
    is_active = Column(Integer, default=1)
    created_at = Column(String, nullable=False, default=now_iso)


class ContractCost(Base):
    """合同成本：以合同（单个项目）为单位归集，用于利润核算。"""

    __tablename__ = "contract_costs"

    id = Column(Integer, primary_key=True)
    contract_id = Column(Integer, ForeignKey("contracts.id", ondelete="CASCADE"), nullable=False)
    category = Column(String, nullable=False)  # COST_CATEGORIES
    amount = Column(Float, nullable=False, default=0)
    supplier_id = Column(Integer, ForeignKey("suppliers.id"))  # 材料成本必填
    installer_id = Column(Integer, ForeignKey("users.id"))  # 施工费用必填
    remark = Column(Text)  # 备注：方便后续查询
    spent_at = Column(String)  # 费用发生日期
    created_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(String, nullable=False, default=now_iso)

    contract = relationship("Contract", back_populates="costs")
    supplier = relationship("Supplier")
    installer = relationship("User", foreign_keys=[installer_id])


class ChangeOrder(Base):
    __tablename__ = "change_orders"

    id = Column(Integer, primary_key=True)
    contract_id = Column(Integer, ForeignKey("contracts.id", ondelete="CASCADE"))
    reason = Column(String)
    amount = Column(Float, default=0)
    approved_at = Column(String)
    approved_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(String, default=now_iso)

    contract = relationship("Contract", back_populates="change_orders")


# ------------------------------------------------------------ 施工管理
class StageTemplate(Base):
    __tablename__ = "stage_templates"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    sort_order = Column(Integer, nullable=False)
    default_days = Column(Integer)
    require_photo = Column(Integer, default=0)
    is_active = Column(Integer, default=1)
    output_doc = Column(String)  # 产出物说明


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        # 上门勘测（contract_id 为空）每个客户唯一
        Index(
            "uq_task_customer_survey",
            "customer_id",
            "stage",
            unique=True,
            sqlite_where=text("contract_id IS NULL"),
        ),
        # 施工工序（contract_id 非空）每份合同每个节点唯一
        Index(
            "uq_task_contract_stage",
            "contract_id",
            "stage",
            unique=True,
            sqlite_where=text("contract_id IS NOT NULL"),
        ),
    )

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), nullable=False)
    contract_id = Column(Integer, ForeignKey("contracts.id", ondelete="CASCADE"))  # 空=上门勘测(客户级)；非空=施工工序(合同级)
    stage = Column(String, nullable=False)
    sort_order = Column(Integer, nullable=False)
    planned_start = Column(String)
    planned_end = Column(String)
    actual_start = Column(String)
    actual_end = Column(String)
    assignee_id = Column(Integer, ForeignKey("users.id"))
    status = Column(String, default="pending")  # pending/ready/doing/done/skipped
    delay_reason = Column(Text)
    skip_reason = Column(Text)
    notes = Column(Text)
    created_at = Column(String, default=now_iso)
    updated_at = Column(String, default=now_iso, onupdate=now_iso)

    customer = relationship("Customer", back_populates="tasks")
    contract = relationship("Contract", back_populates="tasks")
    assignee = relationship("User")


# ------------------------------------------------------------ 案例
# 完工后自动生成的对外展示案例：只保存可公开字段，绝不落客户隐私/商业信息。
CASE_STAGES = {"前期施工", "后期施工"}


class Case(Base):
    __tablename__ = "cases"

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, unique=True, nullable=False)  # 来源工序（去重）
    customer_id = Column(Integer, nullable=False)  # 来源客户（仅内部关联，不级联删除）
    room_label = Column(String, nullable=False)  # 房号信息快照：楼盘名 + 楼栋-单元-房号
    project_name = Column(String)  # 楼盘名称（分享页「工地位置」用）
    building = Column(String)  # 楼栋号（分享页「工地位置」用）
    stage = Column(String, nullable=False)  # 施工工序：前期施工 / 后期施工
    work_date = Column(String)  # 施工时间（单日）
    installer_id = Column(Integer)  # 责任人 id（筛选用）
    installer_name = Column(String)  # 责任人姓名快照（展示用，用户删除后仍可追溯）
    product_type = Column(String)  # 对应合同中的产品类型
    share_token = Column(String, unique=True, nullable=False)  # 外链分享令牌
    share_expires_at = Column(String)  # 分享有效期截止（YYYY-MM-DD HH:MM:SS），空 = 不限
    share_duration = Column(String)  # 时间限制标签（不限/1天/3天/1周/1月），用于表单回显
    # 以下两列自 v1.6.0 起废弃（「按访问次数限制/计数」已取消，改由 share_visits 统计），
    # 保留列以兼容历史数据，不再读写。
    share_max_views = Column(Integer)  # [废弃] 访问次数上限
    share_views = Column(Integer, default=0)  # [废弃] 已访问次数
    share_disabled = Column(Integer, default=0)  # 手动失效开关（1 = 已失效）
    # 公众号草稿同步（v1.8.2）：把案例写成订阅号草稿，人工二次确认后才发表
    wx_draft_status = Column(String, default="none")  # none / running / done / failed
    wx_draft_at = Column(String)  # 最近一次成功同步时间
    wx_draft_note = Column(String)  # 失败原因或提示（成功时为空）
    created_at = Column(String, nullable=False, default=now_iso)

    images = relationship(
        "CaseImage",
        back_populates="case",
        cascade="all, delete-orphan",
        order_by="CaseImage.sort_order",
    )

    @property
    def site_label(self) -> str:
        """工地位置：楼盘名称 + 楼栋号（缺失段自动省略）。"""
        return " ".join(p for p in (self.project_name, self.building) if p)


Index("ix_cases_work_date", Case.work_date)
Index("ix_cases_installer", Case.installer_id)
Index("ix_cases_stage", Case.stage)


class CaseImage(Base):
    """案例展示/广告图片：用户自定义上传，用于对外宣传。"""

    __tablename__ = "case_images"

    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, ForeignKey("cases.id", ondelete="CASCADE"), nullable=False)
    path = Column(String, nullable=False)  # 相对 data/media 的路径
    thumb_path = Column(String)
    source_photo_id = Column(Integer)  # 来源照片 id（施工照片导入时记录；手动上传为 NULL，用于重新同步去重）
    sort_order = Column(Integer, default=0)
    created_at = Column(String, nullable=False, default=now_iso)

    case = relationship("Case", back_populates="images")


Index("ix_case_images_case", CaseImage.case_id)


class ShareVisit(Base):
    """对外分享页的一次访问（匿名，不含任何客户信息）。

    用途：回答「我发出去的案例，客户到底看了没、看了多久、看了几张图」。
    每打开一次分享页记一行；停留时长与图片曝光由前端 beacon 回填（取最大值，幂等）。
    """

    __tablename__ = "share_visits"

    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, ForeignKey("cases.id", ondelete="CASCADE"), nullable=False)
    visitor_id = Column(String(24))  # 匿名访客标识（cookie），仅用于去重统计 UV
    visited_at = Column(String, nullable=False, default=now_iso)
    src = Column(String(16), default="direct")  # 来源：qr / link / direct
    referer_host = Column(String(120))
    ip_hash = Column(String(16))  # sha256(ip + 应用密钥) 前 16 位，不存原始 IP
    is_wechat = Column(Integer, default=0)
    device = Column(String(12))  # mobile / tablet / desktop
    os_name = Column(String(20))
    ua = Column(String(300))
    dwell_ms = Column(Integer, default=0)  # 停留毫秒（前端上报，取最大值）
    viewed_images = Column(Integer, default=0)  # 实际进入视口的图片数
    image_total = Column(Integer, default=0)  # 该案例图片总数（算浏览完成度）


Index("ix_share_visits_case", ShareVisit.case_id)
Index("ix_share_visits_time", ShareVisit.visited_at)
Index("ix_share_visits_visitor", ShareVisit.visitor_id)


# ------------------------------------------------------------ 照片
class Photo(Base):
    __tablename__ = "photos"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), nullable=False)
    task_id = Column(Integer, ForeignKey("tasks.id"))
    contract_id = Column(Integer, ForeignKey("contracts.id"))  # 纸质合同照片归属
    payment_id = Column(Integer, ForeignKey("payments.id"))  # 收款/退款截图归属
    cost_id = Column(Integer, ForeignKey("contract_costs.id"))  # 成本凭证（发票/收据）归属
    kind = Column(String, nullable=False)
    path = Column(String, nullable=False)  # 相对 data/media 的路径
    thumb_path = Column(String)
    width = Column(Integer)
    height = Column(Integer)
    taken_at = Column(String)
    uploaded_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(String, nullable=False, default=now_iso)
    sha256 = Column(String)
    orig_name = Column(String)
    size_bytes = Column(Integer)

    customer = relationship("Customer", back_populates="photos")


Index("ix_photos_customer", Photo.customer_id)
Index("ix_photos_sha", Photo.sha256)
Index("ix_tasks_assignee", Task.assignee_id)
Index("ix_customers_owner", Customer.owner_id)
Index("ix_payments_contract", Payment.contract_id)


# ------------------------------------------------------------ 全文索引
FTS_DDL = [
    """CREATE VIRTUAL TABLE IF NOT EXISTS customers_fts USING fts5(
           name, industry, notes,
           content='customers', content_rowid='id', tokenize='trigram')""",
    """CREATE TRIGGER IF NOT EXISTS customers_fts_ai AFTER INSERT ON customers BEGIN
           INSERT INTO customers_fts(rowid, name, industry, notes)
           VALUES (new.id, new.name, new.industry, new.notes); END""",
    """CREATE TRIGGER IF NOT EXISTS customers_fts_ad AFTER DELETE ON customers BEGIN
           INSERT INTO customers_fts(customers_fts, rowid, name, industry, notes)
           VALUES ('delete', old.id, old.name, old.industry, old.notes); END""",
    """CREATE TRIGGER IF NOT EXISTS customers_fts_au AFTER UPDATE ON customers BEGIN
           INSERT INTO customers_fts(customers_fts, rowid, name, industry, notes)
           VALUES ('delete', old.id, old.name, old.industry, old.notes);
           INSERT INTO customers_fts(rowid, name, industry, notes)
           VALUES (new.id, new.name, new.industry, new.notes); END""",
]

# ------------------------------------------------------------ 运行时设置
class AppSetting(Base):
    """运行时配置（备份路径 / 频率 / 保留份数等）。

    key-value 存库、后台可改、重启即读；避免为了改一个设置去动 .env 并重建容器。
    仅存「非框架级」可变配置，密钥等仍走环境变量。
    （短信服务商与密钥是例外：13叔要求后台可切换——密钥类键由备份流程剔除。）
    """

    __tablename__ = "app_settings"

    key = Column(String, primary_key=True)
    value = Column(String)
    updated_at = Column(String, default=now_iso, onupdate=now_iso)


# ------------------------------------------------------------ 短信验证码
class SmsCode(Base):
    """登录短信验证码（外网双因素）。

    只存 HMAC-SHA256 哈希（随机盐前置），不存明文——库文件/备份泄露也拿不到码。
    验证码与 user_id 绑定：A 账号的码不能登 B 账号；一次性（used_at 置位后作废）。
    """

    __tablename__ = "sms_codes"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    mobile = Column(String, nullable=False)  # 快照：发送时的手机号
    code_hash = Column(String, nullable=False)  # "<salt>:<hmac_sha256>"
    scene = Column(String, nullable=False, default="login")
    attempts = Column(Integer, default=0)
    used_at = Column(String)
    expires_at = Column(String, nullable=False)
    created_ip = Column(String)
    created_at = Column(String, nullable=False, default=now_iso)


# ------------------------------------------------------- 移动端 API Key
class MobileKey(Base):
    """手机 App 的长期 API Key（换会话 Cookie 用）。

    为什么需要它：App 是 WebView 壳，登录态就是一枚 Cookie。外网 Cookie 一过期，
    用户就得重新「账号密码 + 短信验证码」——App 场景下这个体验基本无法接受。
    改成「App 拿一枚长期 Key 换会话 Cookie」后，Key 有效就永远能自愈登录；
    短信只留给浏览器场景。

    安全口径（与 sms_codes 一致）：
    - 明文只在生成时显示一次，库里只存 HMAC-SHA256(APP_SECRET_KEY, 明文)；
    - `key_prefix` 单独一列并建唯一索引：定位候选行用它，避免全表扫 + 全表比较；
    - 可吊销、可设过期，吊销即时生效（每次换 Cookie 都查库，不做进程缓存）；
    - Key 不携带权限：它的权限 = 绑定用户的实时权限（角色/数据范围改了就跟着变）；
    - 用户被禁用、被重置密码（session_version +1）都不影响 Key 本身——Key 是独立的
      「设备凭证」，要收回就显式吊销（审计里能看清是谁收的）。
    """

    __tablename__ = "mobile_keys"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name = Column(String, nullable=False, default="移动端")  # 设备备注，如「13 的 iPhone」
    key_prefix = Column(String, nullable=False, unique=True)  # hvcrm_xxxxxxxxxxxx
    key_hash = Column(String, nullable=False)                 # HMAC-SHA256 十六进制
    created_by = Column(Integer)                              # 仅记录，不建外键
    created_at = Column(String, nullable=False, default=now_iso)
    last_used_at = Column(String)
    last_ip = Column(String)
    last_ua = Column(String)
    expires_at = Column(String)                               # 空 = 长期有效
    revoked_at = Column(String)
    revoked_by = Column(Integer)


# ------------------------------------------------------------ 电子合同模板
class ContractTemplate(Base):
    """电子合同正文模板（带 `{{占位符}}`），后台维护、打印时填数据。

    为什么存库不存文件：模板是「业务文本」——要能在线改、要知道谁改的、
    要能随时回滚到另一份。存文件就得管路径、管上传、管权限，收益不大。

    渲染刻意**不用 Jinja**：模板正文是用户写的，写坏一个 `{%` 就能让整页 500。
    走 services/contract_docs.py 里的纯字符串替换，坏了只是少填几个值。
    """

    __tablename__ = "contract_templates"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)       # 模板名，如「标准工程合同」
    content = Column(Text, nullable=False)      # 正文：HTML + {{占位符}}
    is_default = Column(Integer, default=0)     # 1 = 打印电子合同时默认用这份
    is_active = Column(Integer, default=1)
    created_by = Column(Integer)                # 仅记录，不建外键（与 settled_by 同风格）
    created_at = Column(String, default=now_iso)
    updated_at = Column(String, default=now_iso, onupdate=now_iso)


# ------------------------------------------------------------ 看板方案（v1.16.0）
class DashboardView(Base):
    """首页看板的布局方案。**一律个人私有**（user_id 非空，无共享方案）。

    为什么单独建表而不塞 app_settings：方案要能列出来、改名、删、每人多个，
    key-value 表存不了这种结构；而且布局是高频读写的小 JSON，和设置的生命周期不同。

    layout_json 结构（v=2，12 栅格）：
        {"v":2,"cols":12,"items":[{"id","metric","kind","span","h","opts"}]}
    带版本号是为了将来改栅格（12→24）时按版本迁移，而不是猜着兼容。
    """

    __tablename__ = "dashboard_views"
    __table_args__ = (
        UniqueConstraint("user_id", "name", name="uq_dashboard_view_name"),
        # 每人至多一个默认方案：部分唯一索引（SQLite 支持 WHERE 子句）
        Index(
            "uq_dashboard_view_default",
            "user_id",
            unique=True,
            sqlite_where=text("is_default = 1"),
        ),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name = Column(String, nullable=False)
    layout_json = Column(Text, nullable=False)
    is_default = Column(Integer, default=0)
    created_at = Column(String, nullable=False, default=now_iso)
    updated_at = Column(String, nullable=False, default=now_iso, onupdate=now_iso)

    user = relationship("User")


# 标准 9 个施工工序（文档 6.5）
DEFAULT_STAGES = [
    ("上门勘测", 1, 1, 1, "勘测记录 + 现场照"),
    ("前期施工", 2, 3, 1, "施工照"),
    ("后期施工", 3, 3, 1, "施工照"),
    ("调试验收", 4, 1, 1, "验收单 + 完工照"),
]