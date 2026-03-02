import av
from klvdata.streamparser import StreamParser

container = av.open("2024-09-20_10h44m15s_Merio-EO-HD.ts")
data_stream = next(s for s in container.streams if s.type == "data")

for packet in container.demux(data_stream):
    raw = bytes(packet)

    if not raw:
        continue

    print("------ METADATA ------")

    try:
        parser = StreamParser(raw)

        for klv in parser:
            try:
                for element in klv.items.values():
                    try:
                        print(f"{element.name}: {element.value}")
                    except Exception:
                        pass
            except Exception:
                pass

    except Exception:
        # Ignore les paquets mal formés
        pass

    print()