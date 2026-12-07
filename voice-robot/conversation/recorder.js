class Recorder extends AudioWorkletProcessor {
    constructor() {
        super();
        this.chunkSamples = sampleRate / 10;
        this.buffer = new DataView(new ArrayBuffer(this.chunkSamples * 2));
        this.used = 0;
        this.stopped = false;
        this.port.onmessage = () => {
            this.stopped = true;
            if (this.used) this.sendChunk();
            this.port.postMessage("stop");
        };
    }

    sendChunk() {
        const data = this.used === this.chunkSamples
            ? this.buffer.buffer
            : this.buffer.buffer.slice(0, this.used * 2);
        this.port.postMessage(data, [data]);
        this.buffer = new DataView(new ArrayBuffer(this.chunkSamples * 2));
        this.used = 0;
    }

    process(inputs) {
        const channel = inputs[0]?.[0];
        if (!channel || this.stopped) return true;
        for (const value of channel) {
            const sample = Math.max(-1, Math.min(1, value));
            this.buffer.setInt16(this.used++ * 2, sample * (sample < 0 ? 32768 : 32767), true);
            if (this.used === this.chunkSamples) this.sendChunk();
        }
        return true;
    }
}

registerProcessor("capture-voice", Recorder);
