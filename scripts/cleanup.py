"""Space on the production server after a deploy.

Swarm keeps the containers of a service's previous tasks (task history), and each of them pins
the image version it ran: `docker image prune` frees nothing, and every deploy of a project with a
2 GB Next.js image leaves 2 GB more on a shared server. After a stack has converged, its stopped
containers are removed, then the images of the stack's own repositories and the versions those
containers used, unless a container still uses them (the running versions stay; docker rmi
refuses an image in use). Other projects' containers and images are never touched; an earlier
version can always be pulled again from the registry.
"""
import shlex

CLEANUP_SCRIPT = r'''
stack=__STACK__
prefix=__PREFIX__
containers=$(docker ps -aq --filter "label=com.docker.stack.namespace=$stack" \
    --filter status=exited --filter status=created --filter status=dead)
images=""
if [ -n "$containers" ]; then
    images=$(docker inspect --format '{{.Image}}' $containers | sort -u)
    docker rm $containers > /dev/null
fi
tagged=$(docker images --no-trunc --format '{{.Repository}} {{.ID}}' | awk -v p="$prefix" 'index($1, p) == 1 {print $2}')
removed=0
for image in $(printf '%s\n' $images $tagged | sort -u); do
    docker rmi "$image" > /dev/null 2>&1 && removed=$((removed + 1))
done
echo "Cleanup of $stack: $(printf '%s\n' $containers | grep -c .) stopped containers and $removed images removed, $(df -h --output=avail / | tail -1 | tr -d ' ') free"
'''


def cleanup_script(stack_name: str, image_prefix: str) -> str:
    """The cleanup of one stack; image_prefix selects its repositories (e.g. "ghcr.io/ns/money-")."""
    return (CLEANUP_SCRIPT
            .replace('__STACK__', shlex.quote(stack_name))
            .replace('__PREFIX__', shlex.quote(image_prefix)))
