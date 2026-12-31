import hashlib
import secrets
from datetime import timedelta

from django.db import models
from django.conf import settings
from django.contrib.auth.models import User
from django.utils import timezone

# Create your models here.
class Machine(models.Model):
    name = models.CharField(max_length=64, primary_key=True)
    hostport = models.CharField(max_length=512)
    secret_key = models.CharField(max_length=256)
    cf_tunnels = models.JSONField(null=True, blank=True) # list of {'id': 'id', 'name': 'name'} associated with this machine 

    def __str__(self):
        return self.name

class ProxySession(models.Model):
    session_id = models.CharField(max_length=36, unique=True)
    machine = models.ForeignKey(Machine, on_delete=models.CASCADE)
    proxy_url = models.CharField(max_length=512)
    claimed = models.BooleanField(default=False)
    claimed_by = models.CharField(max_length=256, null=True, blank=True)
    initial_req_is_http = models.BooleanField(default=True) # if the initial request to the proxy will be an HTTP request (as opposed to just a raw TCP connection)
    # SHA-256 (hex) of the one-time token a client must present to claim an HTTP
    # session (a shell). The token itself is only ever shown to the user who made
    # the session. Raw TCP sessions (VM displays) have no token: VNC/SPICE clients
    # can't send one, so they rely on the short claim window instead.
    claim_token_hash = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.session_id} on {self.machine.name}"

    @staticmethod
    def hash_claim_token(token):
        return hashlib.sha256(token.encode()).hexdigest()

    @staticmethod
    def new_claim_token():
        """Return (token, hash) for a new one-time claim token."""
        token = secrets.token_urlsafe(32)
        return token, ProxySession.hash_claim_token(token)

    @classmethod
    def claim_deadline(cls):
        """Sessions created before this can no longer be claimed by the proxy."""
        return timezone.now() - timedelta(seconds=settings.PROXY_SESSION_CLAIM_SECONDS)

    @classmethod
    def delete_expired_unclaimed(cls):
        """Remove sessions nobody claimed in time; the proxy would refuse them anyway."""
        cls.objects.filter(claimed=False, created_at__lt=cls.claim_deadline()).delete()

# this is NOT the source of truth for deployments; this just holds info that would not persist bc they're modified underlying (the replicas desired, when you stop it) and the service name (which needs a concrete way of referencing it)
class Deployment(models.Model):
    name = models.CharField(max_length=256)
    namespace = models.CharField(max_length=256, default="default")
    replicas_desired = models.IntegerField()
    service_name = models.CharField(max_length=256, null=True)
    health_check_url = models.URLField(max_length=512, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["namespace", "name"],
                name="unique_deployment_per_namespace",
            )
        ]

    def __str__(self):
        return f"{self.name} in {self.namespace}"


class KubernetesClusterSettings(models.Model):
    """Single control-plane connection configured by a site administrator."""
    api_server = models.URLField(max_length=512)
    encrypted_credentials = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Kubernetes control plane at {self.api_server}"


class CloudflareAccountSettings(models.Model):
    """Single Cloudflare account used for tunnel and ingress lookups."""
    account_id = models.CharField(max_length=128)
    encrypted_credentials = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Cloudflare account {self.account_id}"


class EmailSettings(models.Model):
    """Single Resend account and sender configuration for automation emails."""
    email_address = models.EmailField(max_length=254)
    domain = models.CharField(max_length=253)
    encrypted_credentials = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Automation email from {self.email_address}"


class RegistryCredential(models.Model):
    """A login for a container registry, for images that not everyone can pull."""
    name = models.CharField(max_length=100)
    registry = models.CharField(max_length=255)  # host, as in image names; "docker.io" for Docker Hub
    # only for repositories below this, such as an organization; blank for the whole registry
    path = models.CharField(max_length=255, blank=True)
    username = models.CharField(max_length=255)
    encrypted_credentials = models.TextField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["registry", "path"]
        constraints = [models.UniqueConstraint(fields=["registry", "path"], name="one_login_per_registry_path")]

    @property
    def scope(self):
        return f"{self.registry}/{self.path}" if self.path else self.registry

    def __str__(self):
        return f"{self.name} ({self.scope})"


class RegistryPullSecret(models.Model):
    """A namespace that the registry logins were copied to (see pull_secrets.py).

    Kept so that changed and removed logins also change there, whatever is deployed by then.
    """
    namespace = models.CharField(max_length=253, unique=True)

    def __str__(self):
        return self.namespace


class OAuthClient(models.Model):
    """An app registered (usually by itself, through dynamic client registration)
    to ask people to connect it to the console's MCP server with OAuth."""

    AUTH_NONE = "none"
    AUTH_SECRET_POST = "client_secret_post"
    AUTH_SECRET_BASIC = "client_secret_basic"
    AUTH_METHOD_CHOICES = (
        (AUTH_NONE, "Public client (PKCE only)"),
        (AUTH_SECRET_POST, "Client secret in the request body"),
        (AUTH_SECRET_BASIC, "Client secret with HTTP Basic"),
    )

    client_id = models.CharField(max_length=64, unique=True)
    # SHA-256 of the client secret; blank for public clients.
    client_secret_hash = models.CharField(max_length=64, blank=True)
    name = models.CharField(max_length=100)
    client_uri = models.CharField(max_length=512, blank=True)
    redirect_uris = models.JSONField(default=list)
    token_endpoint_auth_method = models.CharField(
        max_length=32, choices=AUTH_METHOD_CHOICES, default=AUTH_NONE,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.name} ({self.client_id})"


class UserAccess(models.Model):
    """What someone who isn't a superuser may do (see permissions.py). Without one: nothing."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="access")
    permissions = models.JSONField(default=list)

    class Meta:
        verbose_name_plural = "user access"

    def __str__(self):
        return f"Access of {self.user}"


class UserInvite(models.Model):
    """Someone who was invited by email and has no account yet (see invites.py)."""

    email = models.EmailField(max_length=254, unique=True)
    permissions = models.JSONField(default=list)
    token_hash = models.CharField(max_length=64, unique=True)  # of what is in the emailed link
    # It gives no more than these hold when it is accepted, and goes when they go.
    invited_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="invites")
    api_key = models.ForeignKey("APIKey", on_delete=models.CASCADE, null=True, blank=True)
    sent_at = models.DateTimeField()
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ["-sent_at"]

    def __str__(self):
        return self.email


class APIKey(models.Model):
    """A user-owned API credential. The raw key is only shown at creation."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="api_keys",
    )
    name = models.CharField(max_length=100)
    key_prefix = models.CharField(max_length=16, db_index=True)
    key_hash = models.CharField(max_length=64, unique=True)
    permissions = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    # Set when this "key" is a person's OAuth connection to an app rather than
    # a key they created. Its key_hash is random and never handed out; the app
    # uses short-lived OAuthToken access tokens instead.
    oauth_client = models.ForeignKey(
        OAuthClient, on_delete=models.CASCADE, null=True, blank=True, related_name="grants",
    )
    # The key (or app) that created this one, which can never do more than it.
    created_by = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True, related_name="created_keys",
    )

    @property
    def is_oauth_connection(self):
        return self.oauth_client_id is not None

    def __str__(self):
        return f"{self.name} ({'app' if self.is_oauth_connection else f'{self.key_prefix}…'})"


class OAuthAuthorizationCode(models.Model):
    """A one-time code from the consent screen, exchanged for tokens."""

    code_hash = models.CharField(max_length=64, unique=True)
    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    redirect_uri = models.CharField(max_length=2048)
    code_challenge = models.CharField(max_length=128)
    resource = models.CharField(max_length=512, blank=True)
    permissions = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    # The tokens it was exchanged for (revoked if the code is replayed).
    token = models.ForeignKey("OAuthToken", on_delete=models.SET_NULL, null=True, blank=True)


class OAuthToken(models.Model):
    """An access token and its refresh token, for one OAuth connection.

    Only SHA-256 hashes are stored. Refreshing replaces the pair (the old one
    is revoked), and replaying an old refresh token revokes the connection's
    tokens.
    """

    api_key = models.ForeignKey(APIKey, on_delete=models.CASCADE, related_name="oauth_tokens")
    access_token_hash = models.CharField(max_length=64, unique=True)
    refresh_token_hash = models.CharField(max_length=64, unique=True)
    resource = models.CharField(max_length=512, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    access_expires_at = models.DateTimeField()
    refresh_expires_at = models.DateTimeField()
    refreshed_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)


# going with json bc easier
class Automation(models.Model):
    automation_id = models.CharField(max_length=36, primary_key=True)
    json_data = models.JSONField()  # AutomationData in automation-engine/model.go (see automation_schema.py)

class ResourceUsage(models.Model):
    """Resource usage over time, written by the automation engine (automation-engine/usage.go).

    Each row covers ``resolution`` seconds from ``sampled_at``. Minute rows are kept
    for a week and are rolled up into hourly rows, which are kept for 30 days. There is
    no row for a time nothing could be measured. Columns without a suffix are averages.
    """

    MINUTE = 60
    HOUR = 3600

    resolution = models.PositiveIntegerField()
    sampled_at = models.DateTimeField()
    samples = models.PositiveIntegerField()  # how many readings were averaged

    class Meta:
        abstract = True


class DeploymentUsage(ResourceUsage):
    """Summed over the deployment's pods. A request or limit that isn't set is 0."""

    namespace = models.CharField(max_length=256)
    deployment = models.CharField(max_length=256)
    pod_count = models.FloatField()
    cpu_millicores = models.FloatField()
    cpu_millicores_max = models.FloatField()
    memory_bytes = models.BigIntegerField()
    memory_bytes_max = models.BigIntegerField()
    cpu_request_millicores = models.FloatField()
    cpu_limit_millicores = models.FloatField()
    memory_request_bytes = models.BigIntegerField()
    memory_limit_bytes = models.BigIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["namespace", "deployment", "resolution", "sampled_at"],
                name="unique_deployment_usage",
            )
        ]
        indexes = [models.Index(fields=["resolution", "sampled_at"], name="deployment_usage_time")]


class DeploymentNetworkUsage(ResourceUsage):
    """Bytes a minute, summed over the deployment's pods, from what the daemons see (netlog.go).

    ``samples`` is the number of minutes that were averaged. Apart from DeploymentUsage,
    because it is recorded per machine and can arrive late.
    """

    namespace = models.CharField(max_length=256)
    deployment = models.CharField(max_length=256)
    bytes_received = models.BigIntegerField()
    bytes_received_max = models.BigIntegerField()
    bytes_sent = models.BigIntegerField()
    bytes_sent_max = models.BigIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["namespace", "deployment", "resolution", "sampled_at"],
                name="unique_deployment_network",
            )
        ]
        indexes = [models.Index(fields=["resolution", "sampled_at"], name="deployment_network_time")]


class MachineUsage(ResourceUsage):
    # The name rather than a foreign key: history survives removing a machine and
    # adding it again (the only way to change its address).
    machine = models.CharField(max_length=64)
    cpu_percent = models.FloatField()
    cpu_percent_max = models.FloatField()
    cpu_temp = models.FloatField(null=True)  # Celsius; null when the machine has no sensor
    cpu_temp_max = models.FloatField(null=True)
    memory_used_bytes = models.BigIntegerField()
    memory_used_bytes_max = models.BigIntegerField()
    memory_capacity_bytes = models.BigIntegerField()
    storage_used_bytes = models.BigIntegerField()
    storage_capacity_bytes = models.BigIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["machine", "resolution", "sampled_at"], name="unique_machine_usage",
            )
        ]
        indexes = [models.Index(fields=["resolution", "sampled_at"], name="machine_usage_time")]


class NetworkLogEntry(models.Model):
    """Traffic of a machine's service, deployment or other process with one other host.

    Written by the automation engine (automation-engine/netlog.go) from what the daemons
    see, and kept for a week. Equal connections opened in the same minute share a row.
    What a connection does after its first hour is in ``ongoing`` rows, one per hour.
    """

    # Made by the engine from everything that has to be equal, so later traffic of the
    # same connections adds to the row.
    key = models.UUIDField(unique=True, editable=False)
    # A name rather than a foreign key: the log survives removing the machine.
    machine = models.CharField(max_length=256)

    DEPLOYMENT = "deployment"
    SERVICE = "service"
    POD = "pod"  # one that doesn't belong to a deployment
    kind = models.CharField(max_length=16, blank=True)  # empty if it's none of these
    namespace = models.CharField(max_length=256, blank=True)
    name = models.CharField(max_length=256, blank=True)
    detail = models.CharField(max_length=256, blank=True)  # what is known without a kind

    incoming = models.BooleanField()  # whether the other side opened the connection
    protocol = models.CharField(max_length=8)
    remote_host = models.CharField(max_length=256, blank=True)
    remote_ip = models.GenericIPAddressField(null=True)  # only unknown for visitors through a tunnel
    port = models.PositiveIntegerField()  # the server's side of the connection
    local = models.BooleanField()  # stays on the machine or in the cluster

    # Came in through a Cloudflare tunnel. The remote IP is then the visitor's, and
    # connections counts requests; without one, connections of the tunnel itself.
    tunnel = models.BooleanField(default=False)
    public_host = models.CharField(max_length=256, blank=True)  # what was visited; can be several

    ongoing = models.BooleanField()
    connections = models.BigIntegerField()
    bytes_sent = models.BigIntegerField()
    bytes_received = models.BigIntegerField()
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()

    class Meta:
        ordering = ["-first_seen", "-id"]
        indexes = [
            models.Index(fields=["first_seen", "id"], name="network_log_time"),
            models.Index(fields=["kind", "namespace", "name", "first_seen"], name="network_log_workload"),
        ]


class NetworkLogCollector(models.Model):
    """How far the automation engine is with collecting a machine's network log."""

    RECORDING = "recording"
    OFFLINE = "offline"
    OUTDATED = "outdated"  # the daemon is from before the network log
    UNSUPPORTED = "unsupported"

    machine = models.CharField(max_length=256, primary_key=True)
    status = models.CharField(max_length=16)
    error = models.TextField(blank=True)
    checked_at = models.DateTimeField()
    boot = models.CharField(max_length=64, blank=True)  # changes when the daemon restarts
    position = models.BigIntegerField(default=0)  # in what the daemon recorded since then
    dropped = models.BigIntegerField(default=0)  # records the daemon had to drop since then
    dropped_at = models.DateTimeField(null=True)


class AuditLog(models.Model):
    """An append-only record of something a person (or API key) did.

    Entries describe *events* ("Viewed deployment web in production"), not raw
    HTTP requests. Request bodies, headers and secrets are never stored; only
    whitelisted, non-secret fields end up in ``metadata``.
    """

    SOURCE_UI = "ui"
    SOURCE_API = "api"
    SOURCE_MCP = "mcp"
    SOURCE_AUTOMATION = "auto"
    SOURCE_CHOICES = (
        (SOURCE_UI, "Web console"), (SOURCE_API, "API"), (SOURCE_MCP, "MCP server"),
        (SOURCE_AUTOMATION, "Automation"),
    )

    OUTCOME_SUCCESS = "success"
    OUTCOME_FAILURE = "failure"
    OUTCOME_DENIED = "denied"
    OUTCOME_CHOICES = (
        (OUTCOME_SUCCESS, "Succeeded"),
        (OUTCOME_FAILURE, "Failed"),
        (OUTCOME_DENIED, "Denied"),
    )

    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    # Entries outlive the user and the key, so they also keep what those were called.
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    # Username at the time of the event (also set for failed sign-ins).
    actor = models.CharField(max_length=150, blank=True)
    api_key = models.ForeignKey(
        "APIKey", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="audit_events",
    )
    api_key_name = models.CharField(max_length=150, blank=True)
    source = models.CharField(max_length=8, choices=SOURCE_CHOICES, default=SOURCE_UI)
    action = models.CharField(max_length=64, db_index=True)
    description = models.CharField(max_length=512)
    target_type = models.CharField(max_length=32, blank=True, db_index=True)
    target_id = models.CharField(max_length=512, blank=True)
    outcome = models.CharField(max_length=16, choices=OUTCOME_CHOICES, default=OUTCOME_SUCCESS)
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    ipaddr = models.CharField(max_length=1024)
    user_agent = models.CharField(max_length=512, blank=True)

    class Meta:
        ordering = ["-timestamp", "-id"]

    def __str__(self):
        who = self.actor or "anonymous"
        if self.api_key_name:
            who = f"API key {self.api_key_name} of {who}"
        when = f"{timezone.localtime(self.timestamp):%Y-%m-%d %H:%M:%S %Z}" if self.timestamp else "unsaved"
        return f"[{when}] {who}: {self.description} ({self.outcome})"

# class Automation(models.Model):
#     automation_id = models.CharField(max_length=36, primary_key=True)
#     enabled = models.BooleanField(default=False)
    
#     trigger_type = models.CharField(max_length=64) # time, interval, machines info data refresh
#     trigger_time = models.DateTimeField(null=True) # only used if trigger_type is "time"
#     trigger_every = models.DurationField(null=True) # only used if trigger_type is "interval"

#     condition_exists = models.BooleanField(default=False) # condition is optional
#     condition_variable = models.CharField(max_length=64, null=True)
#     condition_operator = models.CharField(max_length=64, null=True)
#     condition_value = models.CharField(max_length=256, null=True)
#     condition_negate = models.BooleanField(default=False, null=True)

#     action_type = models.CharField(max_length=64) # email

#     action_email_to = models.CharField(max_length=256, null=True) # only used if action_type is "email"
#     action_email_subject = models.CharField(max_length=256, null=True) # only used if action_type is "email"
#     action_email_body = models.TextField(null=True) # only used if action_type is "email"
