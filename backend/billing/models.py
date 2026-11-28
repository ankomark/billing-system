from django.conf import settings
from django.db import IntegrityError, models, transaction
from django.utils import timezone
from django.contrib.auth.models import AbstractUser, UserManager
from django.core.exceptions import ValidationError
from dateutil.relativedelta import relativedelta
import logging
import secrets
import string

logger = logging.getLogger(__name__)

from billing import message_templates
from billing.notifications import notify_customer
from .utils import generate_invoice_number, normalize_mac
from .fields import EncryptedCharField
from .tenancy import TenantManager, get_current_tenant_id


# =====================================================
# TENANT
# =====================================================

class Tenant(models.Model):
    """
    One WiFi operator on the platform.

    Tenant is not itself tenant-scoped — it *is* the scope. Every other model
    in this file (except User, see below) carries a FK to it.
    """

    STATUS_CHOICES = (
        ("trial",      "Trial"),
        ("active",     "Active"),
        ("past_due",   "Past due"),
        ("restricted", "Restricted"),
        ("cancelled",  "Cancelled"),
    )

    name   = models.CharField(max_length=120)
    slug   = models.SlugField(max_length=60, unique=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="trial")

    # Public identity used in subscriber notifications. Replaces the hardcoded
    # "Skylink" strings currently baked into the payment and onboarding paths.
    business_name = models.CharField(max_length=120, blank=True)
    # Two, because one is a person and people are sometimes unreachable. The
    # captive portal shows whichever are set, and a customer standing at a
    # hotspot with no internet has no other way to ask for help.
    support_phone   = models.CharField(max_length=20, blank=True)
    support_phone_2 = models.CharField(max_length=20, blank=True)
    pppoe_prefix  = models.CharField(
        max_length=10,
        default="NET",
        help_text="Prefix for generated PPPoE usernames, e.g. NET-1234-ABC",
    )

    # Identifies the operator in public URLs that carry no JWT: the M-Pesa
    # callback and the hotspot captive portal. Unguessable so a portal cannot be
    # pointed at the wrong operator by editing a URL.
    public_token = models.CharField(max_length=32, unique=True, db_index=True)

    contact_email = models.EmailField(blank=True)
    contact_phone = models.CharField(max_length=20, blank=True)
    created_at    = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    # Days past an invoice due date before an operator is locked out. They are
    # reminded throughout; restriction is never the first they hear of it.
    GRACE_DAYS = 14

    @property
    def is_restricted(self):
        """
        Locked out of their own dashboard, and nothing else.

        Deliberately narrow, and narrower than it once was. Their subscribers
        keep their internet, renewals keep working, money keeps reaching their
        till, walk-up customers can still buy, and every background task keeps
        running. The only thing that stops is the operator's own admin access.

        It briefly refused new walk-up business too, reasoning that an operator
        who loses only a dashboard can ignore an unpaid invoice indefinitely.
        That reversed: refusing a member of the public standing at a hotspot
        charges the cost of the dispute to someone who is not part of it. What
        the platform withholds is its own product — the dashboard — not the
        operator's ability to serve the people in front of them.
        """
        return self.status in ("restricted", "cancelled")

    def plan_limit_exceeded(self, resource):
        """
        Whether adding one more of `resource` would exceed the operator's plan.

        Returns a message to show, or None when there is room. Only ever blocks
        *growth*: an operator over their limit keeps every subscriber they
        already have, because downgrading a plan must not disconnect people who
        are already paying.

        Unlimited is 0, and an operator with no subscription is unlimited too —
        being unbilled should not mean being capped.
        """
        subscription = (
            self.__class__.objects.filter(pk=self.pk)
            .values_list("pk", flat=True)
            .first()
            and TenantSubscription.objects.all_tenants()
            .select_related("plan")
            .filter(tenant_id=self.pk)
            .first()
        )
        if subscription is None:
            return None

        plan = subscription.plan
        if resource == "customers":
            cap = plan.max_customers
            used = Customer.objects.all_tenants().filter(tenant_id=self.pk).count()
            label = "customers"
        elif resource == "routers":
            cap = plan.max_routers
            used = RouterDevice.objects.all_tenants().filter(tenant_id=self.pk).count()
            label = "routers"
        else:
            return None

        if cap and used >= cap:
            return (
                f"Your {plan.name} plan allows {cap} {label} and you have {used}. "
                "Upgrade your plan to add more."
            )
        return None

    def save(self, *args, **kwargs):
        if not self.public_token:
            self.public_token = secrets.token_urlsafe(24)[:32]
        if not self.business_name:
            self.business_name = self.name
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class TenantStatusChange(models.Model):
    """
    Audit trail for every change to an operator's standing.

    Restriction is a commercial action against a business, so "you cut us off
    without warning" needs an answer with dates on it — who changed what, when,
    and why.
    """
    tenant = models.ForeignKey(
        "Tenant", on_delete=models.CASCADE, related_name="status_changes"
    )
    from_status = models.CharField(max_length=12)
    to_status = models.CharField(max_length=12)
    reason = models.TextField(blank=True)
    # Null when the change was automatic rather than a person's decision.
    changed_by = models.ForeignKey(
        "User", null=True, blank=True, on_delete=models.SET_NULL
    )
    automatic = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["tenant", "-created_at"], name="tstatus_tenant_time_idx"),
        ]

    def __str__(self):
        return f"{self.tenant}: {self.from_status} -> {self.to_status}"


class ImpersonationLog(models.Model):
    """
    Every request a platform account makes while viewing as an operator.

    Impersonation means platform staff reading — and potentially changing —
    a real business's customer records, including phone numbers and payment
    history. That is exactly the access that has to be reconstructable
    afterwards, so each request is recorded rather than just the act of
    starting a session.

    One row per request is deliberate. It is more rows than logging only the
    start, but "who looked at this customer's details, and when" is answerable
    from it, and at this scale support sessions are rare.
    """
    platform_user = models.ForeignKey(
        "User", on_delete=models.SET_NULL, null=True, related_name="impersonations"
    )
    tenant = models.ForeignKey(
        "Tenant", on_delete=models.CASCADE, related_name="impersonations"
    )
    method = models.CharField(max_length=10)
    path = models.CharField(max_length=255)
    reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["tenant", "-created_at"], name="imp_tenant_time_idx"),
            models.Index(fields=["platform_user", "-created_at"], name="imp_user_time_idx"),
        ]

    def __str__(self):
        return f"{self.platform_user} viewed {self.tenant} — {self.method} {self.path}"


class AdminActionLog(models.Model):
    """
    Administrative acts on accounts — the ones that change who can get in.

    Distinct from ImpersonationLog, which records reading. This records
    changing: a password reset, a role change, an account disabled. Those are
    the events someone asks about after the fact ("who reset my password, and
    when?"), and none of them are reconstructable from the accounts themselves,
    because each one overwrites the state that preceded it.

    Not tenant-scoped: a platform owner acting on an operator's account belongs
    in one timeline with an operator admin acting on their own staff, and the
    actor is frequently a platform account with no tenant at all.
    """

    RESET_PASSWORD = "reset_password"
    CHANGE_PASSWORD = "change_password"
    CHANGE_USERNAME = "change_username"
    CREATE_USER = "create_user"
    DISABLE_USER = "disable_user"
    ENABLE_USER = "enable_user"
    CHANGE_ROLE = "change_role"
    UPDATE_OPERATOR = "update_operator"
    CONFIGURE_PAYMENTS = "configure_payments"
    CHANGE_PLAN = "change_plan"
    DELETE_OPERATOR = "delete_operator"
    COMP_VOUCHER = "comp_voucher"
    RECORD_PAYMENT = "record_payment"
    ENABLE_MFA = "enable_mfa"
    DISABLE_MFA = "disable_mfa"
    RESET_MFA = "reset_mfa"
    SIGN_OUT_EVERYWHERE = "sign_out_everywhere"

    ACTION_CHOICES = (
        (RESET_PASSWORD, "Reset password"),
        (CHANGE_PASSWORD, "Changed own password"),
        (CHANGE_USERNAME, "Changed username"),
        (CREATE_USER, "Created user"),
        (DISABLE_USER, "Disabled user"),
        (ENABLE_USER, "Enabled user"),
        (CHANGE_ROLE, "Changed role"),
        (UPDATE_OPERATOR, "Updated operator details"),
        (CONFIGURE_PAYMENTS, "Configured payment credentials"),
        (CHANGE_PLAN, "Changed plan"),
        (DELETE_OPERATOR, "Deleted operator permanently"),
        (ENABLE_MFA, "Turned on two-step sign-in"),
        (DISABLE_MFA, "Turned off two-step sign-in"),
        (RESET_MFA, "Reset two-step sign-in"),
        (SIGN_OUT_EVERYWHERE, "Signed out everywhere"),
    )

    actor = models.ForeignKey(
        "User", on_delete=models.SET_NULL, null=True, related_name="admin_actions"
    )
    action = models.CharField(max_length=32, choices=ACTION_CHOICES)
    # Who it was done to. SET_NULL so deleting an account does not erase the
    # record that something was done to it.
    target_user = models.ForeignKey(
        "User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="admin_actions_received",
    )
    target_tenant = models.ForeignKey(
        "Tenant", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="admin_actions",
    )
    # A label that survives the target being deleted.
    target_label = models.CharField(max_length=150, blank=True)
    detail = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"], name="adminlog_time_idx"),
            models.Index(fields=["target_tenant", "-created_at"],
                         name="adminlog_tenant_time_idx"),
        ]

    def __str__(self):
        return f"{self.actor} {self.action} {self.target_label}"


def record_admin_action(actor, action, *, target_user=None, target_tenant=None,
                        detail="", label=None):
    """
    Write one audit row. Never raises — an audit failure must not roll back the
    action it describes, but it must be visible in the logs.
    """
    try:
        return AdminActionLog.objects.create(
            actor=actor if getattr(actor, "pk", None) else None,
            action=action,
            target_user=target_user,
            target_tenant=target_tenant or getattr(target_user, "tenant", None),
            # Whatever the actor actually saw on screen. A tenant's __str__ is
            # its internal name, which can differ from the business name shown
            # to them — and after a deletion this text is all that is left, so
            # it should match what they were looking at when they decided.
            target_label=label or str(target_user or target_tenant or ""),
            detail=detail[:255],
        )
    except Exception:
        logger.exception("[audit] could not record %s by %s", action, actor)
        return None


def set_tenant_status(tenant, new_status, *, reason="", changed_by=None, automatic=False):
    """Change an operator's standing and record why. Returns True if it moved."""
    if tenant.status == new_status:
        return False

    TenantStatusChange.objects.create(
        tenant=tenant,
        from_status=tenant.status,
        to_status=new_status,
        reason=reason,
        changed_by=changed_by,
        automatic=automatic,
    )
    tenant.status = new_status
    tenant.save(update_fields=["status"])
    return True


def default_tenant():
    """
    Owner of a new row when none was passed explicitly.

    Order matters:

    1. The tenant in context — set by middleware on a request, or by
       `tenant_context(...)` in a task or command. This is the normal path and
       is why serializers using `fields = "__all__"` keep working without the
       frontend ever sending a tenant.
    2. Failing that, the sole tenant, if the platform has exactly one. Keeps
       management commands and tests working on a single-operator install.
    3. Otherwise refuse. Guessing here would silently attach a customer,
       payment or router to the wrong operator.
    """
    tenant_id = get_current_tenant_id()
    if tenant_id is not None:
        return tenant_id

    count = Tenant.objects.count()

    if count == 1:
        return Tenant.objects.values_list("pk", flat=True).first()

    if count == 0:
        raise RuntimeError(
            "No Tenant exists. Run migrations, or create one before writing "
            "tenant-scoped rows."
        )

    raise RuntimeError(
        f"No tenant in context and {count} tenants exist, so the owner of this "
        "row is ambiguous. Wrap the write in tenant_context(...) or pass "
        "tenant=... explicitly."
    )


class LoginEvent(models.Model):
    """
    One attempt to sign in, and how it went.

    What the account lockout counts lives in the cache, because it has to
    expire by itself. This is the record a person reads afterwards: an
    operator wondering whether that was them at 03:00, or someone working out
    how an account was got into. Deliberately not tenant-scoped -- it is
    written before anyone is signed in, and read back filtered explicitly.
    """

    SUCCESS = "success"
    FAILED = "failed"
    LOCKED = "locked"
    MFA_FAILED = "mfa_failed"
    OUTCOMES = (
        (SUCCESS, "Signed in"),
        (FAILED, "Wrong username or password"),
        (LOCKED, "Refused: too many failed attempts"),
        (MFA_FAILED, "Wrong verification code"),
    )

    PASSWORD = "password"
    TOTP = "totp"
    BACKUP_CODE = "backup_code"
    ADMIN_SITE = "admin_site"
    METHODS = (
        (PASSWORD, "Password"),
        (TOTP, "Password and authenticator code"),
        (BACKUP_CODE, "Password and backup code"),
        (ADMIN_SITE, "Django admin"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="login_events")
    # Copied from the user at the time, so an operator admin can list their
    # team's sign-ins without a join through accounts that may since have
    # moved.
    tenant = models.ForeignKey(
        "Tenant", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+")
    # What was typed, which may be nobody's username at all.
    username = models.CharField(max_length=150)
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)
    # A hash of the random id the browser keeps for itself -- see
    # services/auth.js. How "a new device" is told from "the same laptop on a
    # different network".
    device = models.CharField(max_length=64, blank=True)
    outcome = models.CharField(max_length=20, choices=OUTCOMES)
    method = models.CharField(max_length=20, choices=METHODS, blank=True)
    new_device = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=["user", "-created_at"]),
            models.Index(fields=["tenant", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.username} {self.outcome} {self.created_at:%Y-%m-%d %H:%M}"


class MFABackupCode(models.Model):
    """
    A one-time code for when the phone with the authenticator is not to hand.

    Stored as a keyed hash, never the code: these are as good as the
    authenticator for getting in. The codes are long random strings, so a
    fast keyed hash is enough -- the slow hashing passwords need is for
    things people choose.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="mfa_backup_codes")
    code_hash = models.CharField(max_length=64, unique=True)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class TenantScopedModel(models.Model):
    """
    Base for every model owned by exactly one operator.

    PROTECT, not CASCADE: removing an operator must never silently destroy
    billing history. Deactivate the tenant instead; deletion is a separate,
    deliberate procedure.
    """

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.PROTECT,
        related_name="+",
        default=default_tenant,
        # blank=True keeps DRF from marking it required on `fields = "__all__"`
        # serializers; the default supplies it.
        blank=True,
    )

    # Filters by the tenant in context automatically. Reaching across operators
    # requires .all_tenants(), so an unscoped read is visible at the call site
    # instead of being the accidental default.
    #
    # Django's _base_manager stays a plain unfiltered Manager, so following a
    # FK (invoice.customer) never fails because of scoping — only queries do.
    objects = TenantManager()

    class Meta:
        abstract = True


# =====================================================
# USER MODEL
# =====================================================

class BillingUserManager(UserManager):
    """
    Makes `manage.py createsuperuser` produce a platform account.

    Without this it would build a user with the default operator role and no
    tenant, which the user_role_matches_tenant_presence constraint rejects —
    so creating a superuser would simply fail. A Django superuser is a
    platform-level account by nature, so that is what it becomes.
    """

    def create_superuser(self, username, email=None, password=None, **extra_fields):
        extra_fields.setdefault("role", "platform_owner")
        extra_fields.setdefault("tenant", None)
        return super().create_superuser(username, email, password, **extra_fields)


class User(AbstractUser):
    # Platform roles run the platform itself and see every operator.
    PLATFORM_OWNER = "platform_owner"
    PLATFORM_STAFF = "platform_staff"
    # Operator roles run one WiFi business and see only their own.
    TENANT_ADMIN = "tenant_admin"
    TENANT_STAFF = "tenant_staff"
    CUSTOMER = "customer"

    PLATFORM_ROLES = (PLATFORM_OWNER, PLATFORM_STAFF)
    TENANT_ROLES = (TENANT_ADMIN, TENANT_STAFF, CUSTOMER)

    ROLE_CHOICES = (
        (PLATFORM_OWNER, "Platform Owner"),
        (PLATFORM_STAFF, "Platform Staff"),
        (TENANT_ADMIN, "Operator Admin"),
        (TENANT_STAFF, "Operator Staff"),
        (CUSTOMER, "Customer"),
    )

    role = models.CharField(
        max_length=20,
        choices=ROLE_CHOICES,
        default=TENANT_ADMIN,
    )

    # Set when someone else chose this account's password — a platform owner
    # resetting a forgotten one. Cleared the moment the holder sets their own.
    must_change_password = models.BooleanField(default=False)

    # Bumped whenever this account's credentials or access change, and carried
    # as a JWT claim. Without it a password reset would not end the sessions it
    # was meant to end: access tokens live 30 minutes and refresh tokens a day,
    # and the token blacklist app is not installed, so an old token would keep
    # working for up to 24 hours after the password it was issued against had
    # been replaced. That is precisely the window a reset exists to close.
    token_version = models.PositiveIntegerField(default=0)

    # Two-step sign-in: a code from an authenticator app (TOTP, RFC 6238) on
    # top of the password. See billing/mfa.py.
    #
    # The secret is encrypted at rest like router passwords are: a database
    # dump alone must not be enough to mint codes. It is written when setup
    # starts and only trusted once `mfa_enabled` is set, which happens when
    # the holder proves their app produces the right codes.
    mfa_secret = EncryptedCharField(blank=True, default="")
    mfa_enabled = models.BooleanField(default=False)
    mfa_enabled_at = models.DateTimeField(null=True, blank=True)
    # The last 30-second step a code was accepted for. A code is good for its
    # whole window, so without this one read over a shoulder could be replayed
    # straight away.
    mfa_last_step = models.BigIntegerField(default=0)

    objects = BillingUserManager()

    def invalidate_sessions(self):
        """
        End every session this account currently has.

        Call after any change that should not be survivable with an old token:
        a password change or reset, or disabling the account.
        """
        self.token_version = models.F("token_version") + 1
        self.save(update_fields=["token_version"])
        self.refresh_from_db(fields=["token_version"])

    @property
    def is_platform_staff(self):
        """Sees every operator. Queries run unscoped for these accounts."""
        return self.role in self.PLATFORM_ROLES

    @property
    def is_tenant_admin(self):
        return self.role == self.TENANT_ADMIN

    @property
    def is_tenant_member(self):
        return self.role in (self.TENANT_ADMIN, self.TENANT_STAFF)

    class Meta(AbstractUser.Meta):
        constraints = [
            # A NULL tenant means "platform staff", and platform staff run
            # unscoped — they see every operator. So an operator account that
            # somehow ended up with a NULL tenant would silently gain
            # platform-wide visibility. Enforced in the database rather than
            # only in application code, because that is a privilege boundary.
            #
            # Written as check= for readability; Django 5.1+ serialises it to
            # condition= in the migration, which is why requirements.txt now
            # floors Django at 5.1.
            models.CheckConstraint(
                check=(
                    (models.Q(role__in=("platform_owner", "platform_staff"))
                     & models.Q(tenant__isnull=True))
                    | (models.Q(role__in=("tenant_admin", "tenant_staff", "customer"))
                       & models.Q(tenant__isnull=False))
                ),
                name="user_role_matches_tenant_presence",
            ),
        ]

    def clean(self):
        super().clean()
        # Mirrors the constraint above so forms and serializers report this as
        # a validation error rather than an IntegrityError.
        if self.role in self.PLATFORM_ROLES and self.tenant_id is not None:
            raise ValidationError(
                {"tenant": "Platform accounts must not belong to an operator."}
            )
        if self.role in self.TENANT_ROLES and self.tenant_id is None:
            raise ValidationError(
                {"tenant": "Operator accounts must belong to an operator."}
            )

    # NULL means platform staff, who see every operator. Deliberately stays
    # nullable — unlike the scoped models it is never tightened.
    #
    # The 0026 backfill assigns every *existing* user to tenant #1 rather than
    # leaving them NULL. That fails closed: an account accidentally left NULL
    # would gain platform-wide visibility once scoping lands in phase 2.
    # Designating real platform staff is a phase 4 task.
    tenant = models.ForeignKey(
        "Tenant",
        on_delete=models.PROTECT,
        related_name="users",
        null=True,
        blank=True,
    )

    def __str__(self):
        return f"{self.username} ({self.role})"


# =====================================================
# ROUTER
# =====================================================

class Station(TenantScopedModel):
    """
    One physical site belonging to an operator.

    An operator with a site in two towns is still one business: one login, one
    bill, one M-Pesa till, one set of packages. A station groups the hardware at
    a place so they can be told apart when monitoring them — it is not a
    second account and deliberately owns none of the commercial concerns.

    Optional throughout. An operator with a single site never creates one, and
    a router with no station behaves exactly as it did before stations existed.
    Nothing backfills a "Main Station" onto operators who did not ask for one.
    """

    name = models.CharField(max_length=100)
    # Short label for lists and generated names, e.g. KLF for Kilifi Town.
    code = models.CharField(max_length=12, blank=True)
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            # Two sites called "Kilifi" within one operator would make the
            # grouping useless. Scoped to the tenant, so different operators may
            # each have a Kilifi.
            models.UniqueConstraint(
                fields=["tenant", "name"], name="unique_station_name_per_tenant"
            ),
        ]

    def __str__(self):
        return self.name


class RouterDevice(TenantScopedModel):
    name = models.CharField(max_length=100)
    ip_address = models.GenericIPAddressField()
    username = models.CharField(max_length=100)
    password = EncryptedCharField()  # encrypted at rest; decrypted transparently on read
    api_port = models.IntegerField(default=8728)

    # failover priority: 1 = best
    priority = models.PositiveIntegerField(default=1)

    # health info
    is_active = models.BooleanField(default=True)
    is_online = models.BooleanField(default=False)
    last_seen = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")

    # How many probes in a row have failed. One failure used to be enough to
    # declare a router down, and failover then moved every subscriber off it
    # within three minutes. On the connections these operators actually run —
    # Starlink, which pauses briefly at satellite handover, and LTE, which
    # blips — that is normal healthy behaviour being read as an outage, and
    # the response was to reconfigure hardware for hundreds of people and
    # move them somewhere else. Then the link came back and they were all on
    # the wrong router.
    consecutive_failures = models.PositiveSmallIntegerField(default=0)
    max_pppoe_sessions = models.PositiveIntegerField(default=0)  # 0 = unlimited

    # How many clients this box is actually serving, as of the last health
    # probe. Hotspot sessions and PPPoE sessions together, because an operator
    # asking "how many people are on at Kilifi" does not mean one or the other.
    #
    # Cached deliberately, and this is the whole reason the field exists rather
    # than the dashboard counting sessions itself. Reading it means connecting
    # to the router, and doing that inside an HTTP request blocks a Gunicorn
    # worker for up to the connect timeout per router — the dashboard is the
    # one page every operator loads first, and an estate with one dead router
    # would hang it for everybody. AdminRouterListView carries the same warning
    # about is_online for the same reason.
    #
    # The health sweep already connects to every router every two minutes and
    # closes the connection again. Counting sessions while it is there costs
    # one extra API call on a connection that has already been paid for.
    #
    # NULL means unknown, not zero. A router that has never been probed, or
    # whose session read failed while the login succeeded, has no number — and
    # showing that as "0 clients" would read as a working site with nobody on
    # it, which is the one answer the operator must not be given by mistake.
    active_sessions = models.PositiveIntegerField(null=True, blank=True)

    # When that count was taken. Its own field rather than reading last_seen,
    # because the two can diverge: the probe can log in (setting last_seen) and
    # still fail to read the session list. A count with no timestamp of its own
    # cannot be shown as stale, and a stale number presented as live is worse
    # than no number.
    active_sessions_at = models.DateTimeField(null=True, blank=True)

    # Which site this box is at. NULL means the operator has not divided their
    # estate into sites, which is the normal case for a single-location
    # business — router selection then behaves exactly as it always has.
    #
    # SET_NULL rather than CASCADE: deleting a site must never delete the
    # routers standing in it, along with every customer attached to them.
    station = models.ForeignKey(
        Station, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="routers",
    )

    # What the box says it is, read from it the first time its credentials are
    # proven to work. Until operators registered their own hardware this was
    # not worth storing: a platform owner typing rows into the Django admin
    # knew which box they meant. Now anyone can add an address and a password,
    # and the only thing that can confirm the row describes the machine the
    # operator thinks it does is the machine.
    #
    # The serial is also the one field that is the same on two rows only when
    # they are the same physical router — which is how a box registered under
    # two operators becomes visible instead of quietly being polled by both.
    identity = models.CharField(max_length=100, blank=True, default="")
    serial_number = models.CharField(max_length=60, blank=True, default="")

    # Identifies this box to its own captive portal.
    #
    # A portal request carries the operator's token and nothing else, so the
    # server could not tell which of an operator's routers a walk-up was
    # standing next to. It guessed — least PPPoE sessions, then priority —
    # which on a hotspot-only estate means every router ties at zero and the
    # winner is arbitrary. A subscriber at one site was provisioned onto the
    # router at another, and paid for a connection that could not reach them.
    #
    # config.js is uploaded per router and already carries the operator token,
    # so this rides along with it. Unguessable for the same reason the tenant's
    # is: a portal must not be able to claim to be somewhere it is not by
    # editing a file.
    #
    # Nullable because rows predate it, and because a portal that does not send
    # one must keep working exactly as it did — see _portal_router().
    public_token = models.CharField(
        max_length=32, unique=True, null=True, blank=True, db_index=True)

    class Meta:
        constraints = [
            # One row per address per operator. Adding the same router twice is
            # an easy mistake to make from a form, and the result is two rows
            # racing to configure one box: failover counts it as two places to
            # put subscribers, and usage collection reads the same sessions
            # twice.
            models.UniqueConstraint(
                fields=["tenant", "ip_address"],
                name="routerdevice_unique_ip_per_tenant",
            ),
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.public_token:
            self.public_token = secrets.token_urlsafe(24)[:32]
            # record_health() and record_identity() both save with
            # update_fields, and a named save drops everything not named. The
            # token would be generated on every probe and written on none of
            # them, so a router polled every two minutes would never acquire
            # one.
            named = kwargs.get("update_fields")
            if named is not None:
                kwargs["update_fields"] = list(named) + ["public_token"]
        return super().save(*args, **kwargs)

    def record_identity(self, *, identity="", serial=""):
        """
        Remember what the router said it was. Only ever called with values that
        came from a successful login, so a failed probe never overwrites a
        known-good identity with nothing.
        """
        fields = []
        if identity and identity != self.identity:
            self.identity = identity[:100]
            fields.append("identity")
        if serial and serial != self.serial_number:
            self.serial_number = serial[:60]
            fields.append("serial_number")
        if fields:
            self.save(update_fields=fields)
        return bool(fields)

    def record_health(self, online, *, error="", cause=""):
        """
        Update this router's health, and log the change if it is one.

        The single place is_online is written. It used to be set from six
        different call sites, each doing its own save, which is why there was
        no history: last_error is one field, so every failure destroyed the
        previous one and nothing recorded that a router had gone down at all.

        Only transitions are written to RouterEvent. The health sweep runs every
        two minutes, so logging each probe would add around 720 rows per router
        per day, all of them saying the same thing as the row before. The edges
        are where the information is.

        A router is not declared down on one missed probe. It takes
        ROUTER_OFFLINE_AFTER_FAILURES in a row — about six minutes at the
        default — because auto-failover migrates every subscriber off an
        offline router, and the links these operators run drop briefly as a
        matter of course. A Starlink handover does not survive six minutes; a
        real outage does. One success resets the count, so a link that recovers
        costs nothing.

        Coming back is immediate. Being cautious about declaring a router dead
        is prudence; being slow to notice it is alive again would just be a
        second outage.

        Returns True if the state changed.
        """
        was_online = self.is_online
        fields = ["is_online", "last_error", "consecutive_failures"]

        if online:
            self.consecutive_failures = 0
            self.is_online = True
            self.last_seen = timezone.now()
            self.last_error = ""
            fields.append("last_seen")
        else:
            self.consecutive_failures += 1
            self.last_error = str(error)[:2000]
            # The error is recorded from the first failure — an operator
            # watching a link degrade should see why before it is condemned —
            # but the flag only turns over once it has failed enough times.
            if self.consecutive_failures >= settings.ROUTER_OFFLINE_AFTER_FAILURES:
                self.is_online = False

        changed = was_online != self.is_online
        online = self.is_online
        self.save(update_fields=fields)

        if changed:
            try:
                RouterEvent.objects.create(
                    tenant_id=self.tenant_id,
                    router=self,
                    kind=RouterEvent.CAME_ONLINE if online else RouterEvent.WENT_OFFLINE,
                    cause="" if online else (cause or RouterEvent.CAUSE_ERROR),
                    detail="" if online else str(error)[:255],
                )
            except Exception:
                # Losing the log entry must not fail the health check that
                # produced it, but it should be visible.
                logger.exception("[router-health] could not record event for %s", self)

        return changed


class RouterEvent(TenantScopedModel):
    """
    When a router changed state, and why.

    RouterDevice carries only current state — is_online, and a last_error that
    each new failure overwrites — so before this there was no way to answer
    "has this router been flapping?" or "how long were we down last night?".
    The health sweep ran every two minutes and threw its result away.

    Transitions only. See RouterDevice.record_health.
    """

    CAME_ONLINE = "came_online"
    WENT_OFFLINE = "went_offline"
    KIND_CHOICES = (
        (CAME_ONLINE, "Came online"),
        (WENT_OFFLINE, "Went offline"),
    )

    # Why it went down. Distinguishing "we could not open a socket" from "the
    # router answered and rejected our credentials" is the difference between
    # a network problem and a configuration one.
    CAUSE_UNREACHABLE = "unreachable"
    CAUSE_AUTH_FAILED = "auth_failed"
    CAUSE_ERROR = "error"
    CAUSE_CHOICES = (
        (CAUSE_UNREACHABLE, "Unreachable"),
        (CAUSE_AUTH_FAILED, "Authentication failed"),
        (CAUSE_ERROR, "Error"),
    )

    router = models.ForeignKey(
        RouterDevice, on_delete=models.CASCADE, related_name="events"
    )
    kind = models.CharField(max_length=16, choices=KIND_CHOICES)
    cause = models.CharField(max_length=16, choices=CAUSE_CHOICES, blank=True)
    detail = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["router", "-created_at"], name="revent_router_time_idx"),
            models.Index(fields=["tenant", "-created_at"], name="revent_tenant_time_idx"),
        ]

    def __str__(self):
        return f"{self.router} {self.kind} at {self.created_at}"


class RouterDailyPeak(TenantScopedModel):
    """
    The most clients one router served at once on one calendar day.

    RouterDevice.active_sessions is the count as of the last health probe, and
    each probe overwrites it -- so "how many were on at the busiest moment
    yesterday" had no answer at all, however full the network got. This keeps
    the high-water mark of that same count, one row per router per day, so
    the dashboard can chart it beside daily revenue.

    Per router rather than per operator. Probes run in parallel and land at
    different moments, so there is no single instant at which the whole estate
    was counted; a router's own peak is exact, and a site filter needs them
    separate anyway. The operator-wide figure is the sum of those -- see
    analytics.peak_clients_series for what that does and does not claim.

    The day is the local calendar day (Africa/Nairobi), the same one the
    revenue chart buckets payments into, so the two bars for a date describe
    the same day.
    """

    router = models.ForeignKey(
        RouterDevice, on_delete=models.CASCADE, related_name="daily_peaks"
    )
    day = models.DateField()
    peak_sessions = models.PositiveIntegerField()
    # When the peak was first reached. A later probe that only equals it
    # leaves this alone, so it says when the network first got that full.
    peak_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["router", "day"], name="router_daily_peak_uniq"),
        ]
        indexes = [
            models.Index(fields=["tenant", "day"], name="rpeak_tenant_day_idx"),
        ]

    def __str__(self):
        return f"{self.router} {self.day}: {self.peak_sessions}"

    @classmethod
    def record(cls, router, count, at):
        """
        Raise today's mark for `router` to `count` if it is higher.

        Two statements rather than a read-modify-write, so two probes of one
        router overlapping (a slow one and the next sweep's) cannot both read
        the old peak and have the lower one win: the conditional UPDATE only
        ever moves the number up.
        """
        day = timezone.localtime(at).date()
        row, created = cls.objects.all_tenants().get_or_create(
            router_id=router.id, day=day,
            defaults={"tenant_id": router.tenant_id,
                      "peak_sessions": count, "peak_at": at},
        )
        if not created:
            cls.objects.all_tenants().filter(
                pk=row.pk, peak_sessions__lt=count,
            ).update(peak_sessions=count, peak_at=at)


_UNSET = object()


def router_uptime(router, since, *, events=_UNSET, prior=_UNSET):
    """
    Availability for one router since `since`, derived from its transitions.

    Deliberately not a single percentage pulled from nowhere. The transition log
    says when state changed, so downtime is the sum of the offline spans, and
    the starting state is whatever the last event before the window said — or
    the current state if there were no events at all, which is the common case
    for a router that has simply been up the whole time.

    `events` and `prior` may be supplied by a caller that has already loaded
    them for several routers at once. Left alone this fetches its own, which
    costs two queries — fine for one router and not for a page listing every
    router an operator owns, where it was four queries per box on a view the
    dashboard polls every ten seconds.

    `prior=None` means "there is genuinely no earlier event", which is why the
    default is a sentinel rather than None.
    """
    now = timezone.now()
    window = (now - since).total_seconds()
    if window <= 0:
        return {"uptime_percent": 100.0, "outages": 0, "downtime_seconds": 0}

    if events is _UNSET:
        events = list(
            RouterEvent.objects.all_tenants()
            .filter(router=router, created_at__gte=since)
            .order_by("created_at")
        )

    if prior is _UNSET:
        prior = (
            RouterEvent.objects.all_tenants()
            .filter(router=router, created_at__lt=since)
            .order_by("-created_at")
            .first()
        )
    if prior is not None:
        online = prior.kind == RouterEvent.CAME_ONLINE
    elif events:
        # No history before the window: the state at the start was the opposite
        # of whatever the first transition inside it moved to.
        online = events[0].kind == RouterEvent.WENT_OFFLINE
    else:
        online = router.is_online

    downtime = 0.0
    outages = 0
    cursor = since
    for event in events:
        if event.kind == RouterEvent.WENT_OFFLINE and online:
            online = False
            outages += 1
            cursor = event.created_at
        elif event.kind == RouterEvent.CAME_ONLINE and not online:
            downtime += (event.created_at - cursor).total_seconds()
            online = True
    if not online:
        downtime += (now - cursor).total_seconds()

    return {
        "uptime_percent": round(max(0.0, 100.0 * (1 - downtime / window)), 2),
        "outages": outages,
        "downtime_seconds": int(downtime),
    }


# =====================================================
# CUSTOMER
# =====================================================

class Customer(TenantScopedModel):
    CONNECTION_TYPES = (
        ("pppoe", "PPPoE"),
        ("hotspot", "Hotspot"),
    )

    user = models.OneToOneField(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="customer_profile",
    )

    full_name = models.CharField(max_length=255)
    # Unique per operator, not globally — the same person may subscribe to two
    # different operators on the platform. See Meta.constraints.
    phone = models.CharField(max_length=20)

    connection_type = models.CharField(
        max_length=10,
        choices=CONNECTION_TYPES,
        default="pppoe",
    )

    router = models.ForeignKey(
        RouterDevice,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    # Identifiers (only one should be used based on connection_type)
    pppoe_username = models.CharField(max_length=100, blank=True)
    pppoe_password = EncryptedCharField(blank=True)  # encrypted at rest
    hotspot_username = models.CharField(max_length=100, blank=True)

    # Optional cap override, in megabytes.
    #
    # Three states, and they are not the same:
    #
    #   None  →  no override; the package's cap applies
    #   0     →  overridden to unlimited, even if the package has a cap
    #   n     →  this subscriber gets n MB, whatever the package says
    #
    # Half the readers of the old field spelled this `custom or package`,
    # which collapses the first two: a subscriber deliberately given an
    # unlimited override silently fell back to the package's ceiling. Every
    # reader now goes through cap_bytes_for() instead of writing it again.
    custom_data_cap_mb = models.PositiveIntegerField(null=True, blank=True)

    status = models.CharField(
        max_length=10,
        choices=(("active", "Active"), ("expired", "Expired")),
        default="active",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "status"],          name="customer_tenant_status_idx"),
            models.Index(fields=["tenant", "pppoe_username"],  name="customer_tenant_pppoe_idx"),
            models.Index(fields=["tenant", "connection_type"], name="customer_tenant_conn_idx"),
        ]
        constraints = [
            # A device MAC identifies exactly one customer *of one operator*.
            # Without this, the public hotspot endpoints resolve a subscriber
            # with .filter(hotspot_username=mac).first() and get whichever row
            # the database happens to return — disclosing one customer's status
            # to another and granting access against the wrong subscription.
            #
            # Partial: hotspot_username is blank for every PPPoE customer, and
            # empty strings do collide in a plain unique index (unlike NULL).
            models.UniqueConstraint(
                fields=["tenant", "hotspot_username"],
                condition=~models.Q(hotspot_username=""),
                name="customer_tenant_hotspot_username_uniq",
            ),
            # Was globally unique. The same person may be a subscriber of two
            # different operators, so uniqueness belongs inside the tenant.
            models.UniqueConstraint(
                fields=["tenant", "phone"],
                name="customer_tenant_phone_uniq",
            ),
            # New. Uniqueness was previously enforced only by a race-prone
            # .exists() check in generate_pppoe_credentials(), with no database
            # constraint at all. PPPoE usernames must be unique on a router, and
            # routers belong to one operator, so tenant scope is the right level.
            models.UniqueConstraint(
                fields=["tenant", "pppoe_username"],
                condition=~models.Q(pppoe_username=""),
                name="customer_tenant_pppoe_username_uniq",
            ),
        ]

    def clean(self):
        # Enforce data integrity: only one identifier should be set
        if self.connection_type == "pppoe" and self.hotspot_username:
            raise ValidationError("Hotspot username should be empty for PPPoE customers")
        if self.connection_type == "hotspot" and self.pppoe_username:
            raise ValidationError("PPPoE username should be empty for hotspot customers")

    def save(self, *args, **kwargs):
        # Skip full validation on partial updates — only validate complete saves
        if not kwargs.get("update_fields"):
            self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.full_name


# =====================================================
# ROUTER FAILOVER LOG
# =====================================================

class RouterFailoverLog(TenantScopedModel):
    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name="failover_logs"
    )
    from_router = models.ForeignKey(
        RouterDevice,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="failover_from"
    )
    to_router = models.ForeignKey(
        RouterDevice,
        on_delete=models.CASCADE,
        related_name="failover_to"
    )
    reason = models.CharField(max_length=50)  # auto_failover | admin_manual
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.customer.full_name} → {self.to_router.name}"


# =====================================================
# PACKAGE
# =====================================================

class Package(TenantScopedModel):
    DURATION_UNITS = [
        ("minutes", "Minutes"),
        ("hours", "Hours"),
        ("days", "Days"),
        ("weeks", "Weeks"),
        ("months", "Months"),
        ("years", "Years"),
    ]

    name = models.CharField(max_length=100)

    download_speed = models.PositiveIntegerField(help_text="Mbps")
    upload_speed = models.PositiveIntegerField(help_text="Mbps")

    price = models.DecimalField(max_digits=10, decimal_places=2)

    duration_value = models.PositiveIntegerField(
        help_text="Number of time units (e.g. 30, 12, 1)"
    )
    duration_unit = models.CharField(
        max_length=10,
        choices=DURATION_UNITS,
        default="days",
    )

    # Megabytes, not gigabytes.
    #
    # This was a whole number of GB, which cannot express the bundles these
    # operators actually sell. A 300 MB daily bundle is 0.29 GB, and a
    # PositiveIntegerField takes that as 0 — which this same field documents
    # as *unlimited*. So every sub-gigabyte package ever created was sold with
    # a cap and provisioned without one, and the smaller the bundle the more
    # completely the cap was ignored.
    #
    # MB is the smallest unit anyone prices in, and 2^32 MB is four petabytes,
    # so there is no ceiling worth worrying about at the other end.
    data_cap_mb = models.PositiveIntegerField(
        default=0,
        help_text="Data cap in MB. 0 = unlimited.",
    )

    is_hotspot = models.BooleanField(
        default=False,
        help_text="Is this a hotspot-only package?"
    )

    is_archived = models.BooleanField(
        default=False,
        help_text="Retired from sale. Existing subscribers keep it; it stops "
                  "being offered to anyone new.",
    )

    max_devices = models.PositiveSmallIntegerField(
        default=1,
        help_text="How many devices one voucher may be used on. 1 means the "
                  "first phone to use it, and only that phone.",
    )

    def clean(self):
        if self.duration_value <= 0:
            raise ValidationError("Duration value must be greater than zero")

    def calculate_expiry(self, start_date=None):
        start = start_date or timezone.now()

        if self.duration_unit == "minutes":
            return start + timezone.timedelta(minutes=self.duration_value)
        if self.duration_unit == "hours":
            return start + timezone.timedelta(hours=self.duration_value)
        if self.duration_unit == "days":
            return start + timezone.timedelta(days=self.duration_value)
        if self.duration_unit == "weeks":
            return start + timezone.timedelta(weeks=self.duration_value)
        if self.duration_unit == "months":
            return start + relativedelta(months=self.duration_value)
        if self.duration_unit == "years":
            return start + relativedelta(years=self.duration_value)

        raise ValueError("Invalid duration unit")

    def __str__(self):
        return (
            f"{self.name} | "
            f"{self.download_speed}/{self.upload_speed} Mbps | "
            f"{self.duration_value} {self.duration_unit}"
        )
# =====================================================
# SUBSCRIPTION
# =====================================================

class Subscription(TenantScopedModel):
    STATUS_CHOICES = (
        ("active", "Active"),
        ("expired", "Expired"),
        ("suspended", "Suspended"),
    )

    customer = models.ForeignKey(
        Customer, on_delete=models.CASCADE, related_name="subscriptions"
    )
    # PROTECT, not CASCADE.
    #
    # Deleting a package used to take every subscription on it, and with them
    # the invoices, the payments and the vouchers — the record that money
    # changed hands, gone because somebody tidied their price list. The confirm
    # dialog said "existing subscriptions are not affected", which was the
    # opposite of what happened.
    #
    # A package that has been sold is part of the billing record and cannot be
    # removed from it. Retiring one is what an operator actually wants, and
    # that is what is_archived is for.
    package = models.ForeignKey(Package, on_delete=models.PROTECT)
    start_date = models.DateTimeField(default=timezone.now)
    expiry_date = models.DateTimeField(blank=True, null=True)
    status = models.CharField(
        max_length=10, choices=STATUS_CHOICES, default="active"
    )

    # The allowance this subscription was SOLD, frozen at purchase.
    #
    # The cap used to be read off the package every time it was needed, which
    # means an operator editing a package rewrites history: raising 24hrs from
    # 5GB to 10GB on 2026-09-13 handed the extra 5GB to all 27 people already
    # on it, and lowering one would cut off somebody mid-package who had paid
    # for the larger bundle. Customer 1813 had spent 5.22GB of a 5GB allowance
    # and was still online, because by the time anything looked the package
    # said 10GB and they were under it.
    #
    # Null means "follow the package", which is what every row written before
    # this field existed does. New rows take a copy at creation, so a price
    # list is free to change without touching anything already sold.
    data_cap_mb = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Cap in MB as sold. Null inherits the package's current cap.",
    )

    # When this subscription's data allowance ran out, and null until it does.
    #
    # The cut-off needs somewhere durable to live, because the danger with a
    # data cap is not failing to disconnect once — it is reconnecting the
    # subscriber a minute later. Everything that puts somebody back on the
    # hardware (auto-failover, the router-health recovery sweep, the
    # provisioning retry, a tenant being re-enabled) funnels through
    # enable_customer_access, which grants against an *active* subscription.
    # Suspending the row is therefore what makes the cut-off stick: there is
    # no longer an active subscription for those paths to find.
    #
    # Kept separate from `status` because "suspended" alone does not say why,
    # and the subscriber's own screen needs to distinguish "your time ran out"
    # from "your data ran out" — they buy different things next.
    capped_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "status"],                  name="sub_tenant_status_idx"),
            models.Index(fields=["tenant", "expiry_date"],             name="sub_tenant_expiry_idx"),
            models.Index(fields=["tenant", "status", "expiry_date"],   name="sub_tenant_status_expiry_idx"),
            # Kept WITHOUT tenant: enforce_subscription_expiry sweeps every
            # operator, so it needs an index that does not lead with tenant.
            models.Index(fields=["status", "expiry_date"],              name="subscription_status_expiry_idx"),
        ]

    def save(self, *args, **kwargs):
        creating = self.pk is None

        if not self.expiry_date:
            self.expiry_date = self.package.calculate_expiry(self.start_date)

        # Taken once, at creation. Re-reading it on every save would put the
        # package back in charge the moment anything else touched the row.
        if creating and self.data_cap_mb is None:
            self.data_cap_mb = self.package.data_cap_mb

        # A window can be shorter than the package sells, never longer.
        #
        # This only ever computed an expiry when none was supplied, so any
        # caller passing one kept it verbatim -- and Subscription is editable
        # in Django admin, where extending a date is one field and a Save.
        # That is where the stretched windows came from: four live on
        # 2026-09-12, every one a comp, including a 6-hour bundle set to run a
        # month and a 2-day bundle set to run thirty. Each was invisible to
        # every sweep, because the row is active, paid and inside its own
        # expiry -- the expiry simply is not the one the package sells.
        #
        # Clamped rather than refused. The paths that reach here include the
        # M-Pesa callback and the counter sale, and a ValidationError in either
        # would fail a purchase over a date nobody meant to set. Shortening is
        # always safe: it hands the customer exactly what they bought.
        #
        # Shorter is left alone on purpose. Cutting a window early is a
        # deliberate act -- 19 rows were truncated in a bulk correction on
        # 2026-08-25 -- and extending them here would invent an entitlement
        # rather than remove one.
        # Skipped when this save is not writing the expiry at all. A caller
        # passing update_fields=["status"] -- which is how expiry sweeps and
        # Payment.save mark a row -- writes that column and nothing else, so
        # clamping here would change the in-memory object, never reach the
        # database, and log that it had done something it had not.
        writing = kwargs.get("update_fields")
        touches_expiry = writing is None or "expiry_date" in writing

        ceiling = self.package.calculate_expiry(self.start_date)
        if (touches_expiry and self.expiry_date
                and (self.expiry_date - ceiling).total_seconds() > 120):
            logger.warning(
                "[subscription] %s expiry %s exceeds what %r sells; clamped "
                "to %s",
                self.pk or "(new)", self.expiry_date, self.package.name,
                ceiling)
            self.expiry_date = ceiling

        # Keep DB writes atomic
        with transaction.atomic():
            super().save(*args, **kwargs)

            # Local imports to avoid circular import issues
            from .models import Invoice
            from .services.pppoe_service import generate_pppoe_credentials

            # Auto-create invoice only on creation
            if creating:
                Invoice.objects.create(
                    customer=self.customer,
                    subscription=self,
                    invoice_number=generate_invoice_number(),
                    total_amount=self.package.price,
                    payment_status="unpaid",
                )

            # Auto-generate PPPoE credentials only once
            if creating and self.customer.connection_type == "pppoe":
                if not self.customer.pppoe_username:
                    username, password = generate_pppoe_credentials(self.customer)
                    self.customer.pppoe_username = username
                    self.customer.pppoe_password = password
                    self.customer.save()

        # External side-effects outside the DB transaction (production safety)
        if creating and self.customer.connection_type == "pppoe":
            if self.customer.pppoe_username and self.customer.pppoe_password:
                try:
                    notify_customer(
                        self.customer.phone,
                        (
                            f"Your {self.customer.tenant.business_name or self.customer.tenant.name} "
                            "PPPoE account is ready!\n"
                            f"Username: {self.customer.pppoe_username}\n"
                            f"Password: {self.customer.pppoe_password}\n"
                            f"Package: {self.package.name}\n"
                            f"Expires: {message_templates.when(self.expiry_date)}"
                        )
                    )
                except Exception:
                    # Notification failures should not break billing state
                    pass

    def __str__(self):
        return f"{self.customer.full_name} - {self.package.name}"


# =====================================================
# INVOICE
# =====================================================

class Invoice(TenantScopedModel):
    PAYMENT_STATUS = (
        ("paid", "Paid"),
        ("unpaid", "Unpaid"),
        ("pending", "Pending"),
    )

    customer = models.ForeignKey(
        Customer, on_delete=models.CASCADE, related_name="invoices"
    )
    subscription = models.OneToOneField(
        Subscription, on_delete=models.CASCADE, related_name="invoice"
    )
    invoice_number = models.CharField(max_length=50, unique=True)
    total_amount = models.DecimalField(max_digits=10, decimal_places=2)
    payment_status = models.CharField(
        max_length=10, choices=PAYMENT_STATUS, default="unpaid"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    # What Safaricom called the push we sent for this invoice.
    #
    # It is the only thing tying a *failed* callback back to us. The account
    # reference identifies a successful one, but Safaricom omits the whole
    # CallbackMetadata block when ResultCode is not 0 — so a push that failed
    # arrives carrying nothing about the invoice, and cannot be told apart
    # from a stranger posting at the endpoint. Recorded when the push is
    # accepted; see MpesaSTKCallbackView.
    mpesa_checkout_request_id = models.CharField(
        max_length=100, blank=True, null=True, db_index=True
    )

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "payment_status"], name="invoice_tenant_status_idx"),
            models.Index(fields=["tenant", "created_at"],     name="invoice_tenant_created_idx"),
        ]

    def __str__(self):
        return self.invoice_number


# =====================================================
# VOUCHER UTILS
# =====================================================

def generate_voucher_code():
    """
    Six characters, and nothing else.

    These used to carry a WIFI- prefix. It read as part of the code, so a
    customer at a counter would be told "WIFI dash Q W I A L E" and type the
    whole thing, or half of it, or ask what the WIFI part meant. Eleven
    characters to dictate over a phone when six carry all the information.

    Six from a 36-symbol alphabet is about 2.2 billion combinations, chosen
    with secrets rather than random. Guessing is bounded by the hotspot_public
    throttle at 30/min, which makes the search space a rounding error while
    leaving room for somebody who mistypes.

    Codes already issued with the prefix keep working: nothing looks the shape
    up, it is matched as a string.
    """
    return "".join(
        secrets.choice(string.ascii_uppercase + string.digits)
        for _ in range(6)
    )


# How many times a collision is worth working around. Six characters is about
# 2.2 billion codes, so the first attempt is nearly always the last; five is
# for the operator who has issued enough of them that "nearly always" has
# started to mean something, not for a generator that has stopped generating.
_MINT_ATTEMPTS = 5


def mint_voucher(subscription, expires_at):
    """
    Create a voucher, and do not let a collision cost a customer their code.

    `Voucher.code` is unique and the code was generated once, with no retry.
    Two customers can never hold the same code — the constraint sees to
    that — but the loser of the race did not get a *different* code, it got an
    IntegrityError. That is raised inside the transaction in `Payment.save()`,
    which runs inside the M-Pesa callback, so the failure lands on somebody
    whose money has already left: no voucher, no SMS, and a callback Safaricom
    will send again to be refused the same way.

    Each attempt takes its own savepoint. Without one, the first IntegrityError
    would poison the surrounding atomic block and the retry would fail on a
    broken transaction rather than on the code.

    The error is re-raised after `_MINT_ATTEMPTS`. Five consecutive collisions
    is not bad luck, it is a generator that has stopped varying, and hiding
    that behind an endless loop would turn one broken payment into a hung
    worker.
    """
    last = None
    for _ in range(_MINT_ATTEMPTS):
        try:
            with transaction.atomic():
                return Voucher.objects.create(
                    code=generate_voucher_code(),
                    subscription=subscription,
                    expires_at=expires_at,
                )
        except IntegrityError as exc:
            last = exc
            logger.warning(
                "[voucher] code collision minting for subscription %s, retrying",
                getattr(subscription, "pk", subscription),
            )
    raise last


# =====================================================
# VOUCHER
# =====================================================

class Voucher(TenantScopedModel):
    code = models.CharField(max_length=30, unique=True)
    subscription = models.ForeignKey(
        Subscription, on_delete=models.CASCADE, related_name="vouchers"
    )

    bound_mac = models.CharField(
        max_length=50,
        blank=True,
        null=True,
        help_text="MAC address bound on first use",
    )

    first_used_at = models.DateTimeField(null=True, blank=True)

    expires_at = models.DateTimeField()
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def is_valid(self):
        return (
            self.is_active
            and timezone.now() <= self.expires_at
        )

    def __str__(self):
        return self.code

class CustomerDevice(TenantScopedModel):
    """
    A device a subscriber has used their access on.

    Access used to be bound to one MAC held on the customer row, so a package
    could only ever be good for a single phone — and a family paying for three
    had no way to say so. This is the same binding, counted.

    A MAC belongs to one subscriber per operator, so a device cannot be shared
    between two accounts to get two allowances out of one payment.
    """

    customer = models.ForeignKey(
        Customer, on_delete=models.CASCADE, related_name="devices")

    # Which package paid for this place.
    #
    # Places used to be counted against the customer while the allowance came
    # from the subscription whose code was typed, and the two are not the same
    # thing. One number can hold several packages at once — a subscriber who
    # bought again because they could not get online, or one whose friend had
    # no M-Pesa balance and put their number into the prompt. Every one of
    # those payments bought its own allowance, and all of them were being made
    # to share the first one's.
    #
    # Counting places against the subscription that granted them is what makes
    # a second payment worth something. Null means a binding made before this
    # was recorded; those are migrated to the subscription that was active when
    # they were made.
    subscription = models.ForeignKey(
        "Subscription", null=True, blank=True,
        on_delete=models.CASCADE, related_name="devices")

    mac_address = models.CharField(max_length=50)
    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(auto_now=True)

    # Blocked is not the same as removed.
    #
    # Removing frees the place — a customer lost their phone and the new one
    # should be able to take its slot. Blocking refuses that particular device
    # even with a valid code, which is what a stolen handset or an abused
    # connection calls for. A blocked device does not hold a place either:
    # blocking should not cost the customer something they paid for.
    blocked = models.BooleanField(default=False)
    blocked_reason = models.CharField(max_length=200, blank=True)
    blocked_at = models.DateTimeField(null=True, blank=True)

    # Who decided this device should hold a place.
    #
    # The purchase flow redeems the code on the phone that paid, the moment
    # M-Pesa confirms — nobody typed anything there, the portal did it. On a
    # one-device package that phone then held the only place, and the
    # television the code was bought for was refused "in use on another
    # device". The customer had paid, and the device standing in their way was
    # their own phone, put there by us.
    #
    # A device that presented the code itself asked to be here. One the
    # purchase flow attached did not, and it yields to a device that did. The
    # flag clears the moment this device is used deliberately, so a phone
    # somebody is actually on stops being displaceable.
    auto_bound = models.BooleanField(default=False)
    # The name the phone gives itself in DHCP ("TECNO-SPARK-40", "Galaxy-A07").
    # A phone keeps it when its private WiFi address rotates, so it is how a
    # new address can be recognised as the same handset -- see
    # services/device_handover. Kept here because the router's own record of
    # it (the DHCP lease) is gone about fifteen minutes after the old address
    # stops renewing, which is exactly when it is needed.
    host_name = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "mac_address"],
                name="customer_device_tenant_mac_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["tenant", "customer"], name="device_tenant_customer_idx"),
        ]

    def save(self, *args, **kwargs):
        # The constraint above compares strings, so it only makes a device
        # unique if every writer spells it the same way. Bound once as
        # "3e:5e:.." and once as "3E:5E:..", one phone held two places on its
        # owner's package and the second one refused them.
        #
        # Safe under update_fields: normalising is idempotent, so a caller
        # saving last_seen alone writes nothing here either way.
        self.mac_address = normalize_mac(self.mac_address)
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.mac_address} ({self.customer_id})"


class ConnectionAttempt(TenantScopedModel):
    """
    Somebody tried to connect and could not.

    Only successes were ever recorded. If twenty people mistyped a code today,
    or a package sold for one device was being passed around a room, the
    operator had no way to know — the customer gives up and the operator hears
    nothing. These are the failures, with enough to act on: what was typed,
    from which device, and why it was refused.

    Kept for a fortnight by the pruning task. This is a diagnostic, not a
    ledger, and a code somebody typed is not worth holding indefinitely.
    """

    INVALID = "invalid"
    EXPIRED = "expired"
    DEVICE_LIMIT = "device_limit"
    BLOCKED = "blocked"
    NO_PROVIDER = "no_provider"

    OUTCOMES = (
        (INVALID, "Code not recognised"),
        # Split out of INVALID, which was counting both. An operator reading
        # "invalid" cannot tell a batch of codes that never worked from a
        # customer whose hour ran out — and those call for opposite responses.
        (EXPIRED, "Code has run out of time"),
        (DEVICE_LIMIT, "Already on the most devices allowed"),
        (BLOCKED, "Device is blocked"),
        (NO_PROVIDER, "Portal could not be identified"),
    )

    # Truncated: long enough to see a typo against a real code, short enough
    # not to become a store of things people typed.
    code_tried = models.CharField(max_length=40, blank=True)
    mac_address = models.CharField(max_length=50, blank=True)
    outcome = models.CharField(max_length=20, choices=OUTCOMES)
    # Which rule refused it, where one outcome covers several. DEVICE_LIMIT
    # alone could not tell "the buyer's phone is protected" from "every device
    # is online" from "no router answered", and those need different fixes --
    # 792 of them in three days on 2026-11-26..28 and no way to say which.
    detail = models.CharField(max_length=40, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "created_at"],
                         name="attempt_tenant_created_idx"),
        ]
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.mac_address} — {self.outcome}"


class TetheringCase(TenantScopedModel):
    """
    One paid connection appears to be feeding a second network.

    A subscriber buys access for their phone, turns on the phone's own hotspot,
    and three friends browse for free. Nothing else in this system can see it:
    the router only ever talks to the phone, so it is one MAC, one session, one
    device against the package's limit. The device count and shared-users stop
    a code being typed into four phones; they say nothing about what is behind
    the one phone that used it.

    What gives it away is the hop counter on the packets — see
    services/tethering.py for how, and for why it is evidence rather than
    proof. The consequence of it being evidence is this table. A single odd
    packet does nothing; a case accumulates observations across sweeps minutes
    apart, and only a sustained one is ever acted on.

    Kept after the fact ends so an operator can see who it was, what was done,
    and whether it was the same person again last week — which is the
    difference between a stranger's laptop and a customer running a business
    off one voucher. Pruned with the rest of the diagnostics.
    """

    WATCHING = "watching"      # seen, not yet enough to act on
    WARNED = "warned"          # texted, access untouched
    THROTTLED = "throttled"    # slowed at the router
    KICKED = "kicked"          # session ended, login page returns
    BLOCKED = "blocked"        # rejected at the router, by the router
    CLEARED = "cleared"        # stopped, and anything applied has been undone

    STATUS_CHOICES = (
        (WATCHING, "Watching"),
        (WARNED, "Warned"),
        (THROTTLED, "Throttled"),
        (KICKED, "Session ended"),
        (BLOCKED, "Blocked"),
        (CLEARED, "Cleared"),
    )

    # Nullable: a suspect address on a router we cannot tie back to a
    # subscriber is still worth showing an operator. It just cannot be texted
    # or throttled by name, so nothing is ever done to it automatically.
    customer = models.ForeignKey(
        Customer, on_delete=models.CASCADE, null=True, blank=True,
        related_name="tethering_cases",
    )
    router = models.ForeignKey(
        RouterDevice, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="tethering_cases",
    )

    ip_address = models.CharField(max_length=45, blank=True)
    mac_address = models.CharField(max_length=50, blank=True)

    # How many routers the traffic crossed before reaching ours: 1 is a device
    # behind the subscriber's phone, 2 is a device behind a router behind it.
    # 0 means the hop counter never gave this address away at all and the case
    # rests on connection count alone, which is held to a longer threshold.
    #
    # Zero is also the default, and has to be. The sweep raises this with
    # max(case.hops, hops), so a default of 1 on an unsaved instance silently
    # floored every new case at one hop — and a busy-only case would have
    # claimed TTL evidence it never had, and been acted on twice as fast as
    # intended. Rows written before this all carry a real 1 or 2.
    hops = models.PositiveSmallIntegerField(default=0)

    # Traffic at both the full hop count and one short of it, from the same
    # address, in the same window. That is the phone itself browsing while
    # something else browses through it — much harder to explain innocently
    # than a mismatch on its own.
    mixed_ttl = models.BooleanField(default=False)

    # More connections open at once than one handset plausibly holds.
    #
    # The hop counter is defeatable — pinning the outgoing value back to 64 is
    # one line on a rooted Android — and an evaded case looks exactly like an
    # honest one. This is the signal that survives that, because a household's
    # worth of devices behind one address cannot hide how many connections it
    # opens. It is also the signal one enthusiastic torrent client sets off on
    # its own.
    #
    # It was corroboration only for exactly that reason, which left it unable
    # to catch the evasion it was written for. It can now open a case alone,
    # held to a threshold twice as long — see busy_observations(). A case with
    # `hops` of zero is one this and nothing else has ever seen.
    high_connections = models.BooleanField(default=False)

    # Seen talking to two operating systems' own servers (Windows Update and
    # Apple push, say) from one address: two devices behind it, which is how
    # a proxy app on the phone shows itself. See tethering.os_rules().
    mixed_os = models.BooleanField(default=False)

    # The address a throttle was actually applied to, which is not necessarily
    # the address the subscriber has now. Leases move. Without recording what
    # was done, lifting the throttle later means guessing — and guessing wrong
    # leaves a queue on the router slowing down whoever inherited the lease,
    # with nothing left anywhere that says why.
    throttled_ip = models.CharField(max_length=45, blank=True)

    # Sweeps that saw it, not packets. The threshold is in sweeps because the
    # question is whether this persisted, and one burst is not persistence.
    observations = models.PositiveIntegerField(default=0)

    # What `observations` stood at when something was last done. The threshold
    # is applied to the difference, which is what lets a session be ended more
    # than once: a kick lasts a moment, so a subscriber who logs back in and
    # carries on must be able to earn another one. Without this the deterrent
    # fires once per case and then never again, however long they keep going.
    acted_observations = models.PositiveIntegerField(default=0)

    status = models.CharField(max_length=12, choices=STATUS_CHOICES,
                              default=WATCHING)

    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(default=timezone.now)
    acted_at = models.DateTimeField(null=True, blank=True)
    notified_at = models.DateTimeField(null=True, blank=True)
    cleared_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=255, blank=True)

    OPEN_STATUSES = (WATCHING, WARNED, THROTTLED, KICKED, BLOCKED)

    class Meta:
        ordering = ["-last_seen"]
        indexes = [
            models.Index(fields=["tenant", "status"],
                         name="tether_tenant_status_idx"),
            models.Index(fields=["tenant", "-last_seen"],
                         name="tether_tenant_seen_idx"),
        ]
        constraints = [
            # One open case per subscriber. Without it every sweep that could
            # not find the previous case would open another, and an operator
            # would be looking at twenty rows for one evening.
            # Spelled out rather than referring to OPEN_STATUSES above: a
            # nested Meta cannot see the enclosing class's attributes.
            models.UniqueConstraint(
                fields=["tenant", "customer"],
                condition=models.Q(
                    status__in=("watching", "warned", "throttled", "kicked")),
                name="tethering_one_open_case_per_customer",
            ),
        ]

    def __str__(self):
        who = self.customer.full_name if self.customer_id else self.ip_address
        return f"{who} — {self.status} ({self.observations} sightings)"


# =====================================================
# PAYMENT
# =====================================================

class Payment(TenantScopedModel):
    PAYMENT_METHODS = (
        ("cash", "Cash"),
        ("mpesa", "M-Pesa"),
        ("bank", "Bank"),
        # Given away: a customer who paid and did not get online, or was let
        # down twice. Recorded as a payment of zero rather than as no payment
        # at all, so it runs the same path as any other — voucher minted,
        # access provisioned, invoice settled — while adding nothing to
        # revenue and appearing in revenue_by_method as its own row with a
        # count and no money. Free internet should be countable.
        ("comp", "Free (no charge)"),
    )

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="payments")
    subscription = models.ForeignKey(Subscription, on_delete=models.CASCADE, related_name="payments")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    method = models.CharField(max_length=10, choices=PAYMENT_METHODS)
    reference = models.CharField(max_length=100, blank=True)
    paid_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "paid_at"],           name="payment_tenant_paid_idx"),
            models.Index(fields=["tenant", "method"],            name="payment_tenant_method_idx"),
            models.Index(fields=["tenant", "paid_at", "method"], name="payment_tenant_paid_method_idx"),
        ]

    def save(self, *args, **kwargs):
        creating = self.pk is None
        super().save(*args, **kwargs)

        if not creating:
            return

        from billing.router_service import (
            enable_customer_access,
            pick_best_router_for_new_customer,
        )

        customer = self.customer
        subscription = self.subscription
        package = subscription.package
        voucher_code = None

        # Resolve the best router BEFORE opening a DB transaction.
        # pick_best_router_for_new_customer() makes TCP connections to every
        # router (up to 5 s per router). Holding DB row locks during that
        # blocking I/O would block concurrent payments for other customers.
        assigned_router = None
        if not customer.router:
            # Must pass the customer: selection is scoped to their operator's
            # routers, otherwise a payment could provision them onto another
            # operator's hardware.
            router, _ = pick_best_router_for_new_customer(customer)
            assigned_router = router

        # DB-only changes inside the transaction (no blocking I/O here)
        with transaction.atomic():
            invoice = subscription.invoice
            invoice.payment_status = "paid"
            invoice.save(update_fields=["payment_status"])

            # The window starts when the money lands, not when they tapped Buy.
            #
            # start_date defaults to the moment the Subscription row is
            # written, which is the moment somebody picks a package -- before
            # the STK push has even been sent. The callback arrives seconds
            # later, and every one of those seconds came off a window the
            # customer had paid for in full. Measured across 200 M-Pesa
            # purchases on 2026-09-12: median 17s, worst 43s, and a 3-hour
            # package delivering 2.994 hours. Small individually, 62 minutes
            # across those 200, and wrong in the direction that favours us.
            #
            # A customer who buys three hours at 07:00 gets until 10:00 --
            # counted from when they paid, spent or not.
            #
            # Only when the expiry is still the one the package implies. An
            # expiry that has been moved by hand is a decision somebody made,
            # and recomputing it here would quietly undo it: the comps granted
            # on 2026-08-26 and 27 carry deliberately stretched windows (a
            # 6-hour bundle set to run a month), and settling one of those
            # later must not shrink it back to six hours.
            untouched = subscription.expiry_date == package.calculate_expiry(
                subscription.start_date)
            if untouched:
                subscription.start_date = timezone.now()
                subscription.expiry_date = package.calculate_expiry(
                    subscription.start_date)
                subscription.status = "active"
                subscription.save(update_fields=[
                    "start_date", "expiry_date", "status"])
            else:
                subscription.status = "active"
                subscription.save(update_fields=["status"])

            # A payment makes the customer active, here rather than only at
            # the counter.
            #
            # The counter-sale endpoint has always set this; the M-Pesa
            # callback never did, so a subscriber swept to `expired` who then
            # bought again kept the flag. That is not cosmetic:
            # enforce_usage_caps scans `customer__status="active"`, so a
            # customer carrying a stale `expired` flag is skipped by cap
            # enforcement altogether and can spend an unlimited allowance on a
            # capped package. Three were in that state on 2026-09-13.
            fields = []
            if assigned_router:
                customer.router = assigned_router
                fields.append("router")
            if customer.status != "active":
                customer.status = "active"
                fields.append("status")
            if fields:
                customer.save(update_fields=fields)

            # Voucher is a DB write — belongs inside the transaction
            if customer.connection_type == "hotspot":
                voucher = mint_voucher(subscription, subscription.expiry_date)
                voucher_code = voucher.code

        # Capture primitives for the closure (avoids stale ORM objects)
        customer_id = customer.id
        subscription_id = subscription.id
        phone = customer.phone
        pkg_name = package.name
        expiry = subscription.expiry_date
        pppoe_username = customer.pppoe_username
        pppoe_password = customer.pppoe_password
        connection_type = customer.connection_type
        _voucher_code = voucher_code

        # Branding belongs to the operator, not the platform. This customer is
        # theirs and has never heard of us, so the message must carry their
        # business name and their support number.
        tenant_id = customer.tenant_id
        brand = customer.tenant.business_name or customer.tenant.name
        support = customer.tenant.support_phone

        def _post_payment_effects():
            # Runs after the DB transaction commits — safe to call external systems
            from billing.models import Customer as _Customer
            from billing.models import Subscription as _Subscription
            from billing.tenancy import tenant_context

            fresh = (
                _Customer.objects.all_tenants()
                .select_related("router")
                .get(id=customer_id)
            )

            from billing import message_templates as templates

            common = {
                "brand": brand,
                "package": pkg_name,
                "expiry": templates.when(expiry),
                "support": support or "",
            }

            if connection_type == "hotspot" and _voucher_code:
                message = templates.render(
                    templates.VOUCHER, tenant=tenant_id,
                    voucher=_voucher_code, **common)
            elif connection_type == "pppoe":
                message = templates.render(
                    templates.PPPOE, tenant=tenant_id,
                    username=pppoe_username, password=pppoe_password, **common)
            else:
                return

            # Their routers, their SMS credentials.
            with tenant_context(tenant_id):
                # Through the task rather than inline, so a router that is
                # briefly unreachable — a reboot, a power cut — is retried
                # instead of costing this customer the access they just paid
                # for. If it still cannot, the operator is told.
                try:
                    from billing.tasks.provisioning import ensure_customer_access_task
                    # The package this payment bought, not whichever package
                    # the customer holds that runs longest.
                    ensure_customer_access_task.delay(
                        customer_id, reason="payment",
                        subscription_id=subscription_id)
                except Exception:
                    # No broker reachable. Better to try once here than to
                    # leave a paying customer with nothing because the queue
                    # was down.
                    logger.exception(
                        "[payment] could not queue provisioning for %s, "
                        "attempting inline", customer_id)
                    enable_customer_access(
                        fresh, _Subscription.objects.all_tenants()
                        .select_related("invoice", "package")
                        .filter(id=subscription_id).first())

                # Queued, for the same reason provisioning above is queued, and
                # it took longer to apply here than it should have. For a
                # hotspot customer this message *is* what they bought — the
                # voucher code exists nowhere else they can reach except the
                # page they are standing on, and one 502 from the SMS provider
                # used to lose it permanently. Each channel retries inside its
                # own task.
                #
                # It also gets the send off this thread. Payment rows are
                # created inside the M-Pesa callback request, so a synchronous
                # send was up to 15s of SMS plus 10s of WhatsApp that Safaricom
                # spent waiting for its 200 — and a callback that times out is
                # a callback Safaricom sends again.
                try:
                    from billing.tasks.notification_tasks import notify_customer_task
                    notify_customer_task.delay(phone, message, tenant_id=tenant_id)
                except Exception:
                    # No broker reachable. One blocking attempt beats a paying
                    # customer never learning their code.
                    logger.exception(
                        "[payment] could not queue the %s message for customer "
                        "%s — sending inline", connection_type, customer_id)
                    try:
                        notify_customer(phone, message)
                    except Exception:
                        # Previously `pass`, which is how a paid-for voucher
                        # code could go missing leaving nothing anywhere that
                        # said so. Whatever else is true, this must be findable.
                        logger.exception(
                            "[payment] customer %s has paid and could not be "
                            "sent %s on %s — nothing was delivered",
                            customer_id,
                            "their voucher code" if _voucher_code
                            else "their connection details",
                            phone)

        transaction.on_commit(_post_payment_effects)

    def __str__(self):
        return f"{self.customer.full_name} - {self.amount}"


# =====================================================
# EXPIRY REMINDER LOG
# =====================================================

class ExpiryReminderLog(TenantScopedModel):
    REMINDER_TYPES = (
        ("3_days", "3 Days Before"),
        ("1_day", "1 Day Before"),
    )

    subscription = models.ForeignKey(
        Subscription, on_delete=models.CASCADE, related_name="reminder_logs"
    )
    reminder_type = models.CharField(max_length=10, choices=REMINDER_TYPES)
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("subscription", "reminder_type")

    def __str__(self):
        return f"{self.subscription} - {self.reminder_type}"


# =====================================================
# ACCESS AUDIT LOG
# =====================================================

class AccessAuditLog(TenantScopedModel):
    ACTION_CHOICES = (
        ("deactivate", "Deactivate"),
        ("activate", "Activate"),
        ("device_blocked", "Device blocked"),
        ("device_unblocked", "Device unblocked"),
        ("device_removed", "Device removed"),
        ("voucher_deactivated", "Voucher deactivated"),
    )

    customer = models.ForeignKey(
        Customer, on_delete=models.CASCADE, related_name="audit_logs"
    )
    subscription = models.ForeignKey(
        "Subscription", on_delete=models.SET_NULL, null=True, blank=True
    )
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.customer.full_name} — {self.action} — {self.created_at:%Y-%m-%d %H:%M}"


# =====================================================
# MESSAGE DELIVERY LOG
# =====================================================

class MessageLog(TenantScopedModel):
    """
    Every notification this operator tried to send, and what came back.

    M-Pesa has had this since its callback was written: a row per transaction,
    a page listing the failures, and an operator holding a receipt number who
    can go and look. Messaging had nothing. A send that failed reached
    logger.error and stopped there, which is a file on a server an operator
    cannot read and would not know to ask for.

    That is not a hypothetical gap. An operator lost a day to a rejected sender
    ID: every message failing, a valid API key, a credit balance that read
    correctly, and no way to see the one line that said why. Somebody had to
    post to the provider by hand and print the response to find it. A row here
    would have answered it in a glance.

    Successes are recorded too, not only failures. The recurring support
    question is "the customer says their code never arrived" — and "we sent it,
    the provider took it, here is when" is an answer, where silence is not.
    Pruned by prune_message_logs; see billing/tasks/notification_tasks.py.
    """

    CHANNELS = (
        ("sms", "SMS"),
        ("whatsapp", "WhatsApp"),
    )

    # Three outcomes, not two, because "the provider refused this" and "we
    # never got an answer" need different actions from whoever is reading. A
    # refusal is a thing to go and fix; a transport failure is a thing that may
    # already have retried and succeeded.
    STATUSES = (
        ("sent", "Sent"),
        ("refused", "Refused"),
        ("failed", "Failed"),
    )

    channel = models.CharField(max_length=10, choices=CHANNELS)
    phone = models.CharField(max_length=32, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES)

    # The provider's own code — "1004", "1009". Blank where there is none:
    # WhatsApp does not issue them, and neither does a timeout.
    status_code = models.CharField(max_length=20, blank=True)

    # What we would otherwise have written to the log, in the provider's words
    # where it gave any. This is the column the page exists for.
    reason = models.TextField(blank=True)

    # The body as sent. It is how "did the voucher code go out, and which one"
    # gets answered without guessing, and it is the operator's own message to
    # their own subscriber.
    message = models.TextField(blank=True)

    # The provider's own handle for this message, from the send response.
    #
    # Worth storing because it is the only identifier the two systems share.
    # Matching a row here against the provider's outbox otherwise means reading
    # timestamps and counting characters — that is genuinely how a delivery was
    # confirmed once, by noticing "SMS test OK" is eleven characters and the
    # outbox said eleven. It is also what their support will ask for.
    #
    # Blank where there is none: a refusal is not given one, and WhatsApp is a
    # different provider with a different response.
    message_id = models.CharField(max_length=64, blank=True)

    # What the provider charged for it, in their units — "0.5" per part.
    #
    # Decimal rather than the string they send, so "what did that broadcast
    # cost" is a sum over rows instead of arithmetic on the balance before and
    # after, which counts anything else sharing the account.
    #
    # Null where the provider gave no figure, which is not the same as free.
    message_cost = models.DecimalField(
        max_digits=8, decimal_places=4, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            # Named, and under thirty characters. 0061 created these with
            # names that were neither: it set them directly in the migration,
            # where nothing checks the length, while the model left them
            # unnamed. So Django derived hash names, found different ones in
            # the database, and every makemigrations offered to rename indexes
            # on a table that was otherwise correct. Naming them here settles
            # it, and the length limit is a system check (models.E034) that
            # Index() itself does not apply — the original names were 32.
            #
            # The page's default view: this operator's failures, newest first.
            models.Index(fields=["tenant", "status", "-created_at"],
                         name="msglog_tenant_status_idx"),
            # And the whole ledger in the same order, for the "All" tab and for
            # the pruning sweep, which deletes by age.
            models.Index(fields=["tenant", "-created_at"],
                         name="msglog_tenant_time_idx"),
        ]

    def __str__(self):
        return f"{self.channel} → {self.phone} — {self.status} — {self.created_at:%Y-%m-%d %H:%M}"


# =====================================================
# SYSTEM SETTINGS
# =====================================================

class SystemSetting(TenantScopedModel):
    """
    Generic key/value store for system configuration:
    - MPESA_CONSUMER_KEY
    - MPESA_CONSUMER_SECRET
    - MPESA_SHORTCODE
    - MPESA_PASSKEY
    - MPESA_CALLBACK_URL
    - AT_USERNAME
    - AT_API_KEY
    - WHATSAPP_TOKEN
    - WHATSAPP_PHONE_ID
    """
    # Unique per operator, not globally: each operator holds their own M-Pesa
    # and messaging credentials under the same key names, so their payments
    # settle to their own till.
    key = models.CharField(max_length=200)
    value = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "key"],
                name="systemsetting_tenant_key_uniq",
            ),
        ]

    def __str__(self):
        return self.key


# =====================================================
# MPESA TRANSACTIONS (RECONCILIATION)
# =====================================================

class MpesaTransaction(TenantScopedModel):
    RESULT_STATUS = (
        ("success", "Success"),
        ("failed", "Failed"),
    )

    mpesa_receipt = models.CharField(max_length=50, unique=True, blank=True, null=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    phone_number = models.CharField(max_length=20, blank=True, null=True)

    account_reference = models.CharField(max_length=100, blank=True, null=True)
    merchant_request_id = models.CharField(max_length=100, blank=True, null=True)
    checkout_request_id = models.CharField(max_length=100, blank=True, null=True)

    invoice = models.ForeignKey(
        Invoice,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mpesa_transactions",
    )
    payment = models.ForeignKey(
        Payment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mpesa_transactions",
    )

    processed = models.BooleanField(default=False)
    error_message = models.TextField(blank=True)

    raw_payload = models.JSONField()
    status = models.CharField(max_length=10, choices=RESULT_STATUS)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "status"],              name="mpesa_tenant_status_idx"),
            models.Index(fields=["tenant", "processed"],           name="mpesa_tenant_processed_idx"),
            models.Index(fields=["tenant", "status", "processed"], name="mpesa_tenant_status_proc_idx"),
            models.Index(fields=["tenant", "created_at"],          name="mpesa_tenant_created_idx"),
        ]

    def __str__(self):
        return f"{self.mpesa_receipt or 'NO-RECEIPT'} - {self.status}"


# =====================================================
# USAGE TRACKING
# =====================================================

class PPPoEUsageSnapshot(TenantScopedModel):
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="usage_snapshots")
    date = models.DateField()
    rx_bytes = models.BigIntegerField(default=0)
    tx_bytes = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("customer", "date")


class PPPoEUsageState(TenantScopedModel):
    """
    Stores last seen router counters so we can compute deltas safely.

    Per station, for the reason HotspotUsageState carries in full: a session's
    counters belong to the router serving it, and they start at zero there. A
    subscriber whose account exists on two routers -- which is how a PPPoE
    account roams -- would otherwise have the second station read as a counter
    that had gone backwards, which is indistinguishable from a reboot and
    caused the interval to be discarded on every poll.

    Latent rather than observed on this estate: two PPPoE subscribers, neither
    with a session on more than one router when this was checked. It is the
    same fault under a different name, and the shape is worth not leaving in
    place behind the hotspot one being fixed.
    """
    customer = models.ForeignKey(
        "Customer", on_delete=models.CASCADE,
        related_name="pppoe_usage_states")
    router = models.ForeignKey(
        "RouterDevice", null=True, blank=True, on_delete=models.CASCADE,
        related_name="pppoe_usage_states",
        help_text="The station these counters were read from. Null is a row "
                  "written before counters were kept per station.",
    )
    last_rx_bytes = models.BigIntegerField(default=0)
    last_tx_bytes = models.BigIntegerField(default=0)
    last_seen_at = models.DateTimeField(null=True, blank=True)

    # How long the session we last read had been up.
    #
    # This is what tells a reconnect apart from a quiet interval, and the
    # counters cannot do it on their own. A PPPoE session's byte counters live
    # on its interface, and RouterOS destroys that interface when the session
    # ends and builds a new one at zero when it comes back — so after a
    # reconnect the collector saw a number smaller than the one it stored and
    # could not tell whether the subscriber had reconnected or the router had
    # rebooted. It assumed the worst, rebaselined, and discarded the interval.
    #
    # Uptime rises monotonically within a session and restarts with it, so a
    # value below the stored one is a new session and nothing else. Nullable
    # because a router that will not report uptime must keep working — the
    # collector falls back to the old counter comparison when it is None.
    last_uptime_seconds = models.BigIntegerField(null=True, blank=True)

    # Everything this subscriber has ever used, across every session.
    #
    # The per-interval rows in PPPoEUsageRecord are the ledger and stay the
    # source of truth for billing and caps. These are the running totals, kept
    # here because that is the question being asked when somebody reconnects
    # and wants to know what they have used — answering it by summing every
    # delta row a subscriber has ever produced is a table scan on the one table
    # that grows fastest.
    #
    # A reconnect does not reset them. That is the whole point: the session
    # counters restart at zero and these do not.
    total_download_bytes = models.BigIntegerField(default=0)
    total_upload_bytes = models.BigIntegerField(default=0)
    total_uptime_seconds = models.BigIntegerField(default=0)

    # How many times the collector has seen this subscriber's session restart.
    #
    # Reconnects observed, not sessions held: the first session a subscriber
    # ever has is not a reconnect and does not count, and a drop that begins
    # and ends between two polls is invisible to a poller and cannot count
    # either. It is a floor, and it is useful as one — a line that flaps
    # produces a rising number here with very little traffic against it, which
    # is the shape of a fault rather than of usage.
    reconnect_count = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = [("customer", "router")]

    def __str__(self):
        return f"UsageState({self.customer_id}@{self.router_id})"


class PPPoEUsageRecord(TenantScopedModel):
    """
    Stores usage deltas per interval (e.g., every 5 minutes).
    """
    customer = models.ForeignKey("Customer", on_delete=models.CASCADE, related_name="pppoe_usage_records")
    router = models.ForeignKey("RouterDevice", null=True, blank=True, on_delete=models.SET_NULL)
    period_start = models.DateTimeField(default=timezone.now)
    period_end = models.DateTimeField(default=timezone.now)

    download_bytes = models.BigIntegerField(default=0)  # rx delta
    upload_bytes = models.BigIntegerField(default=0)    # tx delta

    # Seconds the subscriber was actually connected during this interval.
    #
    # Not the same as period_end - period_start, which is only how long it was
    # between two polls. A subscriber who drops for four of the five minutes
    # between them has one interval of wall-clock time and one minute of
    # connection, and billing a time-based package on the former would charge
    # for an outage.
    uptime_seconds = models.BigIntegerField(default=0)

    # Whether the session this row covers had restarted since the last poll.
    #
    # Worth a column rather than being inferred later: it marks the rows whose
    # byte counts are a whole young session rather than a delta between two
    # readings, and it is the only record that a reconnect happened at all —
    # /ppp/active forgets a session the moment it ends.
    session_restarted = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["customer", "period_start"]),
            # The operator-wide question -- how much did the network carry
            # since X -- had only (customer, period_start) to go on, so every
            # usage panel scanned all of an operator's rows (2.75M, 506 MB on
            # the hotspot table) to keep a few days of them. The byte columns
            # ride along so the sums are answered from the index alone.
            # Created concurrently; see migration 0076.
            models.Index(fields=["tenant", "period_start"],
                         include=["download_bytes", "upload_bytes"],
                         name="ppusage_tenant_period_idx"),
        ]

    def __str__(self):
        return f"{self.customer_id} {self.period_start:%Y-%m-%d %H:%M}"


class HotspotUsageState(TenantScopedModel):
    """
    The counters last seen for one subscriber's account, on one router.

    Per account, which means per device per station -- because that is what
    RouterOS meters. A hotspot account is named for one MAC on one router and
    its counters start at zero and only climb, so a subscriber with two phones
    at two sites has four sets of counters and one pair per person cannot
    describe any of them.

    Holding only one pair, keyed to the subscriber, went wrong twice. Traffic
    at a second station looked like a counter that had gone backwards, which
    reads as a router reboot, so it re-baselined and threw the interval away,
    every poll. And the collector matched sessions against
    `customer.hotspot_username` -- a single MAC -- while `mac-auth-mode` names
    every session after the device's own address, so any subscriber online on
    a different handset was invisible to it. 85 of 347 entitled devices were
    in exactly that state on 2026-09-13: usage recorded as zero, the data cap
    never firing from our side, while the router's own limit-bytes-total cut
    them off with nothing here able to say why.

    A row is created the first time an account is seen and records nothing
    that time. There is no delta without a baseline: treating the first
    reading as one is what would charge a subscriber their entire session in
    a single interval the moment this model changed shape.
    """
    customer = models.ForeignKey(
        "Customer",
        on_delete=models.CASCADE,
        related_name="hotspot_usage_states"
    )
    router = models.ForeignKey(
        "RouterDevice",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="hotspot_usage_states",
        help_text="The station these counters were read from. Null is a row "
                  "written before counters were kept per station.",
    )
    mac_address = models.CharField(
        max_length=17, blank=True, default="",
        help_text="The device whose account these counters belong to. Blank "
                  "is a row written before counters were kept per device.",
    )
    last_rx_bytes = models.BigIntegerField(default=0)
    last_tx_bytes = models.BigIntegerField(default=0)
    last_seen_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = [("customer", "router", "mac_address")]

    def __str__(self):
        return (f"HotspotState({self.customer_id}@{self.router_id}"
                f"/{self.mac_address})")


class HotspotUsageRecord(TenantScopedModel):
    """
    Delta-based usage records (safe for reconnects)
    """
    customer = models.ForeignKey(
        "Customer",
        on_delete=models.CASCADE,
        related_name="hotspot_usage_records"
    )
    router = models.ForeignKey(
        "RouterDevice",
        null=True,
        blank=True,
        on_delete=models.SET_NULL
    )

    period_start = models.DateTimeField()
    period_end = models.DateTimeField()

    download_bytes = models.BigIntegerField(default=0)
    upload_bytes = models.BigIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["customer", "period_start"]),
            # The operator-wide question -- how much did the network carry
            # since X -- had only (customer, period_start) to go on, so every
            # usage panel scanned all of an operator's rows (2.75M, 506 MB on
            # the hotspot table) to keep a few days of them. The byte columns
            # ride along so the sums are answered from the index alone.
            # Created concurrently; see migration 0076.
            models.Index(fields=["tenant", "period_start"],
                         include=["download_bytes", "upload_bytes"],
                         name="hsusage_tenant_period_idx"),
        ]


class UsageRecord(TenantScopedModel):
    CONNECTION_TYPES = (
        ("pppoe", "PPPoE"),
        ("hotspot", "Hotspot"),
    )

    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name="usage_records",
    )

    connection_type = models.CharField(
        max_length=10,
        choices=CONNECTION_TYPES,
    )

    date = models.DateField()
    rx_bytes = models.BigIntegerField(default=0)
    tx_bytes = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("customer", "date", "connection_type")
        ordering = ["date"]

    def total_mb(self):
        return (self.rx_bytes + self.tx_bytes) / (1024 * 1024)

    def __str__(self):
        return f"{self.customer.full_name} - {self.date}"


# =====================================================
# PLATFORM BILLING
# =====================================================
# The second billing layer, and the one place where confusing the two would be
# expensive. Everything above bills a *subscriber* on behalf of an operator,
# and settles into that operator's till. Everything below bills an *operator*
# on behalf of the platform, and settles into the platform's own till.
#
# The names are deliberately unlike Invoice/Payment, and platform invoice
# numbers use a PINV- prefix against the subscriber INV-, so the two are never
# mistaken for each other in a database, a log line, or an M-Pesa statement.

class PlatformSetting(models.Model):
    """
    Platform-wide configuration — notably the platform's own M-Pesa till.

    Deliberately NOT tenant-scoped, unlike SystemSetting: these are the
    platform owner's credentials, used to collect from operators. Keeping them
    in a separate table means an operator administering their own settings can
    never read or overwrite them.
    """
    key = models.CharField(max_length=200, unique=True)
    value = models.TextField(blank=True)

    def __str__(self):
        return self.key


class PlatformPlan(models.Model):
    """
    What the platform charges an operator. A global catalogue, not per-operator.
    """
    name = models.CharField(max_length=80)
    slug = models.SlugField(max_length=60, unique=True)

    price = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text="Charged to the operator each billing period",
    )
    billing_period_days = models.PositiveIntegerField(default=30)

    # 0 means unlimited. Enforcement of these is phase 6 — recorded here so a
    # plan can be defined now and enforced when suspension lands.
    max_customers = models.PositiveIntegerField(default=0)
    max_routers = models.PositiveIntegerField(default=0)

    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["price"]

    def __str__(self):
        return f"{self.name} ({self.price})"


class TenantSubscription(TenantScopedModel):
    """One operator's current plan with the platform."""

    STATUS_CHOICES = (
        ("trialing", "Trialing"),
        ("active", "Active"),
        ("past_due", "Past due"),
        ("cancelled", "Cancelled"),
    )

    plan = models.ForeignKey(PlatformPlan, on_delete=models.PROTECT)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="trialing")

    current_period_start = models.DateTimeField(default=timezone.now)
    current_period_end = models.DateTimeField()
    trial_ends_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # One plan per operator at a time. Changing plan updates this row.
            models.UniqueConstraint(fields=["tenant"], name="one_platform_plan_per_tenant"),
        ]

    def save(self, *args, **kwargs):
        if not self.current_period_end:
            self.current_period_end = self.current_period_start + timezone.timedelta(
                days=self.plan.billing_period_days
            )
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.tenant} on {self.plan.name}"


class TenantInvoice(TenantScopedModel):
    """What an operator owes the platform for one billing period."""

    STATUS_CHOICES = (
        ("unpaid", "Unpaid"),
        ("paid", "Paid"),
        ("void", "Void"),
    )

    subscription = models.ForeignKey(
        TenantSubscription, on_delete=models.PROTECT, related_name="invoices"
    )
    # PINV- prefix, globally unique — same reasoning as subscriber invoice
    # numbers: the platform M-Pesa callback carries no tenant context and
    # resolves the operator from this value alone.
    number = models.CharField(max_length=50, unique=True)

    period_start = models.DateTimeField()
    period_end = models.DateTimeField()

    amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="unpaid")

    due_date = models.DateTimeField()
    issued_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-issued_at"]
        constraints = [
            # One invoice per operator per period — the generator is idempotent
            # and safe to re-run after a partial failure.
            models.UniqueConstraint(
                fields=["tenant", "period_start"],
                name="one_platform_invoice_per_tenant_period",
            ),
        ]
        indexes = [
            models.Index(fields=["tenant", "status"], name="tinvoice_tenant_status_idx"),
            models.Index(fields=["status", "due_date"], name="tinvoice_status_due_idx"),
        ]

    @property
    def is_overdue(self):
        return self.status == "unpaid" and self.due_date < timezone.now()

    def __str__(self):
        return self.number


class TenantPayment(TenantScopedModel):
    """An operator paying the platform. Settles into the platform's till."""

    METHODS = (
        ("mpesa", "M-Pesa"),
        ("bank", "Bank"),
        ("manual", "Manual"),
    )

    invoice = models.ForeignKey(
        TenantInvoice, on_delete=models.PROTECT, related_name="payments"
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    method = models.CharField(max_length=10, choices=METHODS)
    reference = models.CharField(max_length=100, blank=True)
    paid_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-paid_at"]

    def save(self, *args, **kwargs):
        creating = self.pk is None
        super().save(*args, **kwargs)

        if not creating:
            return

        # Settle the invoice and roll the billing period forward.
        with transaction.atomic():
            invoice = self.invoice
            invoice.status = "paid"
            invoice.save(update_fields=["status"])

            subscription = invoice.subscription
            subscription.status = "active"
            subscription.current_period_start = invoice.period_end
            subscription.current_period_end = invoice.period_end + timezone.timedelta(
                days=subscription.plan.billing_period_days
            )
            subscription.save(update_fields=[
                "status", "current_period_start", "current_period_end",
            ])

            # Restriction is lifted here rather than waiting for a sweep, so an
            # operator who pays is not left locked out.
            #
            # Through set_tenant_status, not a direct write: this used to set
            # the column itself, so being reinstated by paying left no
            # TenantStatusChange row and the history showed a restriction that
            # apparently never ended.
            tenant = invoice.tenant
            if tenant.status in ("past_due", "restricted"):
                set_tenant_status(
                    tenant, "active",
                    reason=f"Payment {self.reference or self.id} received",
                    automatic=True,
                )

    def __str__(self):
        return f"{self.tenant} paid {self.amount}"
