import re

with open("/home/super/.config/tmux/scripts/clipboard.sh", "r") as f:
    content = f.read()

# Patch copy text
pattern_copy = re.compile(r'(if \[ "\$cmd" = "copy" \]; then\n.*?input=\$\(cat\)\n.*?\[ -z "\$input" \] && exit 0\n)', re.DOTALL)
new_copy = r"""\1
    # Broadcast text clipboard cluster-wide
    # Escape quotes properly using jq
    escaped_input=$(jq -R -s '.' <<< "$input")
    curl -s -m 1 -X POST "http://100.64.120.18:8095/api/clipboard/broadcast" \
        -H "Content-Type: application/json" \
        -d "{\"data\": ${escaped_input}, \"node_id\": \"$(hostname)\", \"type\": \"text\"}" >/dev/null 2>&1 &
"""
content = pattern_copy.sub(new_copy, content)

# Patch copy image
pattern_img = re.compile(r'(elif \[ "\$cmd" = "copy-base64-image" \]; then\n.*?input=\$\(cat\)\n.*?\[ -z "\$input" \] && exit 0\n)', re.DOTALL)
new_img = r"""\1
    # Broadcast image clipboard cluster-wide
    curl -s -m 1 -X POST "http://100.64.120.18:8095/api/clipboard/broadcast" \
        -H "Content-Type: application/json" \
        -d "{\"data\": \"$input\", \"node_id\": \"$(hostname)\", \"type\": \"image\"}" >/dev/null 2>&1 &
"""
content = pattern_img.sub(new_img, content)

with open("/home/super/.config/tmux/scripts/clipboard.sh", "w") as f:
    f.write(content)
