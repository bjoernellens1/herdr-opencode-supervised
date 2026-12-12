import json, socket, sys

path, terminal, action, text = sys.argv[1:]
with socket.socket(socket.AF_UNIX) as conn:
    conn.settimeout(20)
    conn.connect(path)
    data = {"terminal": terminal, "action": action, "text": text}
    conn.sendall(json.dumps(data).encode() + b"\n")
    with conn.makefile("rb") as stream:
        raw = stream.readline(4096)
        response = json.loads(raw)
        if response.get("error"):
            print(response["error"], file=sys.stderr)
            sys.exit(1)
        print(json.dumps(response))
