import av
from klvdata.streamparser import StreamParser

container = av.open("2024-09-20_10h44m15s_Merio-EO-HD.ts")
data_stream = next(s for s in container.streams if s.type == "data")

parser = StreamParser()

for packet in container.demux(data_stream):
    raw = bytes(packet)

    if not raw:
        continue

    for klv in parser.parse(raw):
        print("------ METADATA ------")
        for element in klv:
            print(element)