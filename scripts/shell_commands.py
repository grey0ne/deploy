from scripts.constants import project_env

PRINT_COMMAND = """
    GREEN='\033[0;32m'
    RED='\033[0;31m'
    NC='\033[0m'

    function print_status () {
        echo "${GREEN}$1${NC}"
    }

    function print_error () {
        echo "${RED}$1${NC}" >&2
    }
"""

GET_ADDR = """
for ADDR in $(ip addr show "eth0" | awk '/inet / {print $2}')
do
    if [[ $ADDR == *16 ]]
    then
        RESULT_ADDR=${ADDR::-3}
    fi
done
"""

def get_login_registry_script() -> str:
    return f"""
        {PRINT_COMMAND}
        print_status "Login to registry {project_env.registry_hostname}"
        echo {project_env.registry_password} | docker login {project_env.registry_hostname} --username {project_env.registry_username} --password-stdin
    """

JOIN_SWARM = """
if [ "$(docker info --format '{{.Swarm.LocalNodeState}}')" = "active" ]; then
    print_status "Swarm already initialized"
else
    print_status "Initializing swarm"
    docker swarm init --advertise-addr $RESULT_ADDR
fi
"""

# The swarm's ports (2377/tcp management, 7946/tcp+udp gossip, 4789/udp VXLAN) listen on every
# address of the server, the public one too. Nodes talk over private addresses only, so the ports
# are dropped for any other source. Own nft table (never Docker's, never `flush ruleset`), loaded
# atomically and again at boot by its unit; idempotent. DEPLOY_SERVER_ROOT: the tests' scratch root.
SWARM_FIREWALL_TABLE = "deploy_swarm"

CLOSE_SWARM_PORTS = f"""
SWARM_FW_ROOT="${{DEPLOY_SERVER_ROOT:-}}"
SWARM_FW_RULES="$SWARM_FW_ROOT/etc/deploy/swarm-firewall.nft"
SWARM_FW_UNIT="$SWARM_FW_ROOT/etc/systemd/system/deploy-swarm-firewall.service"
if ! command -v nft > /dev/null; then
    print_status "Installing nftables"
    DEBIAN_FRONTEND=noninteractive apt-get install -y nftables > /dev/null
fi
mkdir -p "$(dirname "$SWARM_FW_RULES")" "$(dirname "$SWARM_FW_UNIT")"
cat > "$SWARM_FW_RULES" <<'EOF'
table inet {SWARM_FIREWALL_TABLE}
delete table inet {SWARM_FIREWALL_TABLE}
table inet {SWARM_FIREWALL_TABLE} {{
    chain input {{
        type filter hook input priority filter; policy accept;
        iifname "lo" accept
        ip saddr {{ 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 }} accept
        tcp dport {{ 2377, 7946 }} drop
        udp dport {{ 4789, 7946 }} drop
    }}
}}
EOF
cat > "$SWARM_FW_UNIT" <<'EOF'
[Unit]
Description=Docker Swarm ports closed to public addresses (deploy)
Before=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/deploy/swarm-firewall.nft

[Install]
WantedBy=multi-user.target
EOF
if nft -f "$SWARM_FW_RULES"; then
    systemctl daemon-reload
    systemctl enable --quiet deploy-swarm-firewall.service
    print_status "Swarm ports closed to public addresses"
else
    print_error "Swarm firewall rules not applied"
fi
"""

def get_init_swarm_script() -> str:
    return f"""
        {PRINT_COMMAND}
        {GET_ADDR}
        {get_login_registry_script()}
        {JOIN_SWARM}
        {CLOSE_SWARM_PORTS}
    """

CREATE_PRODNET = """
if [ -z "$(docker network ls -q -f name=^prodnet$)" ]; then
    print_status "Creating prodnet network"
    docker network create --driver overlay --attachable prodnet
fi
"""

def get_init_balancer_script() -> str:
    return f"""
        {PRINT_COMMAND}
        {GET_ADDR}
        {JOIN_SWARM}
        {CLOSE_SWARM_PORTS}
        {CREATE_PRODNET}
    """

SETUP_DOCKER = """
if [ -x "$(command -v docker)" ]; then
   echo "Docker already installed"
else
    # Add Docker's official GPG key:
    apt update
    apt upgrade -y
    apt install ca-certificates curl -y
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc

    # Add the repository to Apt sources:
    echo \
      "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian \
      $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
      tee /etc/apt/sources.list.d/docker.list > /dev/null
    apt update
    apt install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin -y
fi
"""