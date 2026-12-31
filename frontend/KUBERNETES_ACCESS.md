# Kubernetes control-plane access

The console talks directly to the Kubernetes API on the control node. The
machine daemon credentials are separate and do not grant Kubernetes API access.

## Create a limited service-account credential

Run these commands on the control node (or wherever an administrator's
`kubectl` already has access):

```sh
kubectl apply -f frontend/kubernetes-rbac.yaml
```

For a short-lived token (preferred where rotation is practical):

```sh
kubectl -n kube-system create token mechanicaldinosaurs-console --duration=24h
```

For a long-lived token, create a ServiceAccount token Secret. Kubernetes will
populate its `token` data:

```sh
cat <<'EOF' | kubectl apply -f -
apiVersion: v1
kind: Secret
metadata:
  name: mechanicaldinosaurs-console-token
  namespace: kube-system
  annotations:
    kubernetes.io/service-account.name: mechanicaldinosaurs-console
type: kubernetes.io/service-account-token
EOF

kubectl -n kube-system get secret mechanicaldinosaurs-console-token \
  -o jsonpath='{.data.token}' | base64 --decode
```

This manually created token Secret is long-lived and does not automatically
expire. Treat it as a password: store it only in the app environment or the
encrypted settings form, restrict access to it, and rotate it periodically by
deleting/recreating the Secret and replacing the configured token. The service
account can list/manage deployments and services, read pods, logs and nodes,
create PVCs, and create Secrets and change the one named
`mechanicaldinosaurs-registries`; it is not bound to cluster-admin.

If you applied `kubernetes-rbac.yaml` before, apply it again after an update.
Without access to nodes the console can't warn about images that aren't built for
their architecture, and without access to Secrets it can't deploy images that need
one of the registry logins saved in the settings.

Get the API server address and CA certificate:

```sh
kubectl config view --raw --minify \
  -o jsonpath='{.clusters[0].cluster.server}'
kubectl config view --raw --minify \
  -o jsonpath='{.clusters[0].cluster.certificate-authority-data}' \
  | base64 --decode
```

The API address must be reachable from the console host, commonly
`https://<control-node-dns-or-ip>:6443`. The TLS certificate must be valid for
that DNS name/IP. Do not disable TLS verification or expose port 6443 to the
public internet; allow access from the console host only.

In the staff-only **Linked APIs → Kubernetes** tab, enter the API URL, token,
and CA certificate PEM, click **Test connection**, then **Save**.
Alternatively set these environment variables:

```text
KUBERNETES_API_URL=https://<control-node-dns-or-ip>:6443
KUBERNETES_TOKEN=<service-account-token>
KUBERNETES_CA_CERT_FILE=/path/to/server-ca.crt
CONSOLE_CREDENTIALS_ENCRYPTION_KEY=<generated-fernet-key>
```

Generate the encryption key once and keep it stable across restarts and
deployments (losing/changing it makes UI-saved Kubernetes and Cloudflare
credentials unreadable):

```sh
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

Install the Python requirements into the **same interpreter** that runs Django.
For example, if the runner uses a virtual environment:

```sh
frontend/.venv/bin/python -m pip install -r frontend/requirements.txt
```
