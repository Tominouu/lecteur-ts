import av

container = av.open("2024-09-20_10h44m15s_Merio-EO-HD.ts")

video_stream = next(s for s in container.streams if s.type == "video")
data_stream = next(s for s in container.streams if s.type == "data")

for packet in container.demux((video_stream, data_stream)):
    if packet.stream.type == "data":
        print("---- KLV PACKET ----")
        print("PTS:", packet.pts)
        print("Size:", packet.size)
        print(bytes(packet)[:32])  # aperçu brut