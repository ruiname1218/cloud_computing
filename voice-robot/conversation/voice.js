const button = document.querySelector("#talk");
const label = document.querySelector("#label");
const statusLine = document.querySelector("#status");
const voicePicker = document.querySelector("#voice");
const lineSummaryNote = document.querySelector("#line-summary-note");
const PRE_ROLL_FRAMES = 3;
const SPEECH_START_FRAMES = 2;
const SILENCE_FRAMES = 6;
const MAX_RECORDING_FRAMES = 66;
const LISTENING = "聞いています。話しかけてください。";
let context;
let processor;
let conversation;
let lineSummaryEnabled = false;
let bufferedTurns = false;

async function loadVoices() {
    const response = await fetch("/voices");
    if (!response.ok) return;
    const catalog = await response.json();
    bufferedTurns = catalog.transport === "buffered";
    lineSummaryEnabled = catalog.lineSummary === true;
    if (catalog.lineBroadcast) {
        lineSummaryNote.textContent = "会話を終えると、要約をLINE公式アカウントの友だち全員に送ります。";
    }
    lineSummaryNote.hidden = !lineSummaryEnabled;
    if (catalog.voices.length < 2) return;
    for (const voice of catalog.voices) voicePicker.add(new Option(voice.label, voice.id));
    voicePicker.value = catalog.default;
    voicePicker.parentElement.hidden = false;
    const previous = localStorage.getItem("conversation-voice");
    if (catalog.voices.some(voice => voice.id === previous)) voicePicker.value = previous;
}

function replyPlayer() {
    let queuedUntil = 0;
    let played;
    const sources = new Set();

    return {
        play(buffer) {
            const source = context.createBufferSource();
            source.buffer = buffer;
            source.connect(context.destination);
            const now = context.currentTime;
            const start = queuedUntil > now ? queuedUntil : now + 0.10;
            queuedUntil = start + buffer.duration;
            statusLine.textContent = "返答を再生しています。";
            played = new Promise(resolve => {
                source.onended = () => {
                    sources.delete(source);
                    source.disconnect();
                    resolve();
                };
            });
            source.start(start);
            sources.add(source);
        },
        playPCM(data) {
            const view = new DataView(data);
            const buffer = context.createBuffer(1, view.byteLength / 2, 16000);
            const samples = buffer.getChannelData(0);
            for (let i = 0; i < samples.length; i++) samples[i] = view.getInt16(i * 2, true) / 32768;
            this.play(buffer);
        },
        finished() {
            return played;
        },
        stop() {
            for (const source of sources) source.stop();
        },
    };
}

function micEnabled(session, enabled) {
    for (const track of session.mic.getAudioTracks()) track.enabled = enabled;
}

function stopConversation(message = "会話を終了しました。") {
    const session = conversation;
    conversation = undefined;
    if (session) {
        clearTimeout(session.resumeTimer);
        if (session.turn) {
            clearTimeout(session.turn.timeout);
            session.turn.socket.close();
            session.turn.player.stop();
        }
        for (const track of session.mic.getTracks()) track.stop();
        session.source.disconnect();
        session.worklet.disconnect();
        session.worklet.port.close();
        session.silence.disconnect();
    }
    button.dataset.recording = "false";
    label.textContent = "会話を始める";
    voicePicker.disabled = false;
    statusLine.textContent = message;
}

async function endConversation() {
    const summary = conversation.summary;
    stopConversation();
    if (!summary?.turns.length) return;
    button.disabled = true;
    statusLine.textContent = "会話をまとめてLINEに送っています。";
    try {
        const response = await fetch("/line-summary", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify(summary),
        });
        const result = await response.json();
        if (!response.ok || !(result.sent || result.queued)) throw new Error(result.error);
        statusLine.textContent = result.queued
            ? "LINEへの要約送信を受け付けました。"
            : "会話の要約をLINEに送りました。";
    } catch (error) {
        statusLine.textContent = error.message || "LINEに要約を送れませんでした。";
    } finally {
        button.disabled = false;
    }
}

async function startConversation() {
    button.disabled = true;
    statusLine.textContent = "マイクを準備しています。";
    let mic;
    try {
        context ??= new AudioContext({sampleRate: 16000});
        await context.resume();
        await voiceConfiguration;
        processor ??= context.audioWorklet.addModule("/recorder.js?v=live");
        await processor;
        mic = await navigator.mediaDevices.getUserMedia({audio: {
            channelCount: 1,
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: false,
        }});
        if (typeof context.setSinkId === "function") {
            const devices = await navigator.mediaDevices.enumerateDevices();
            const hdmi = devices.find(device => device.kind === "audiooutput" && /hdmi/i.test(device.label));
            if (hdmi) await context.setSinkId(hdmi.deviceId).catch(() => {});
        }
        const source = context.createMediaStreamSource(mic);
        const worklet = new AudioWorkletNode(context, "capture-voice");
        const silence = context.createGain();
        silence.gain.value = 0;
        const summary = lineSummaryEnabled ? {id: crypto.randomUUID(), turns: []} : undefined;
        const session = {mic, source, worklet, silence, summary, recent: [], phase: "listening", preRoll: [], loud: 0, noise: 0.002};
        worklet.port.onmessage = ({data}) => {
            if (conversation === session && data instanceof ArrayBuffer) captureFrame(session, data);
        };
        source.connect(worklet).connect(silence).connect(context.destination);
        conversation = session;
        button.dataset.recording = "true";
        label.textContent = "会話を終える";
        statusLine.textContent = LISTENING;
    } catch (error) {
        if (mic) for (const track of mic.getTracks()) track.stop();
        statusLine.textContent = error.name === "NotAllowedError"
            ? "ブラウザでマイクの使用を許可してください。"
            : "マイクを開始できません。USBマイクの接続を確認してください。";
    } finally {
        button.disabled = false;
    }
}

function frameLevel(data) {
    const pcm = new DataView(data);
    let squared = 0;
    for (let offset = 0; offset < pcm.byteLength; offset += 2) {
        const sample = pcm.getInt16(offset, true) / 32768;
        squared += sample * sample;
    }
    return Math.sqrt(squared / (pcm.byteLength / 2));
}

function captureFrame(session, data) {
    if (session.phase !== "listening" && session.phase !== "speaking") return;
    const level = frameLevel(data);
    const speechThreshold = Math.max(0.008, session.noise * 2.8);
    if (session.phase === "listening") {
        session.preRoll.push(data);
        if (session.preRoll.length > PRE_ROLL_FRAMES) session.preRoll.shift();
        if (level < speechThreshold) {
            session.loud = 0;
            session.noise += (level - session.noise) * 0.08;
            return;
        }
        if (++session.loud >= SPEECH_START_FRAMES) startTurn(session);
        return;
    }

    const turn = session.turn;
    if (turn.socket.readyState === WebSocket.OPEN) turn.socket.send(data);
    else if (turn.socket.readyState === WebSocket.CONNECTING) turn.pending.push(data);
    turn.frames++;
    turn.quiet = level < speechThreshold * 0.8 ? turn.quiet + 1 : 0;
    if (turn.quiet >= SILENCE_FRAMES || turn.frames >= MAX_RECORDING_FRAMES) {
        session.phase = "waiting";
        micEnabled(session, false);
        statusLine.textContent = "返答を作っています。";
        if (turn.socket.readyState === WebSocket.OPEN) turn.socket.send("stop");
    }
}

function bufferedTurn(voice, history) {
    const audio = [];
    const controller = new AbortController();
    const transport = {
        readyState: WebSocket.CONNECTING,
        close() {
            transport.readyState = WebSocket.CLOSED;
            controller.abort();
        },
        async send(frame) {
            if (frame !== "stop") {
                audio.push(frame);
                return;
            }
            try {
                // Each chunk is small enough to pass to fromCharCode.
                const pcm = btoa(audio.map(chunk => String.fromCharCode(...new Uint8Array(chunk))).join(""));
                const response = await fetch("/turn", {
                    method: "POST",
                    headers: {"Content-Type": "application/json"},
                    body: JSON.stringify({voice, pcm, history}),
                    signal: controller.signal,
                });
                const message = await response.json();
                if (transport.readyState === WebSocket.OPEN) {
                    transport.onmessage({data: JSON.stringify(message)});
                }
            } catch {
                if (transport.readyState === WebSocket.OPEN) {
                    transport.onmessage({data: JSON.stringify({error: "AWSに接続できませんでした。"})});
                }
            }
        },
    };
    queueMicrotask(() => {
        if (transport.readyState === WebSocket.CONNECTING) {
            transport.readyState = WebSocket.OPEN;
            transport.onopen();
        }
    });
    return transport;
}

function startTurn(session) {
    const options = new URLSearchParams({pcm: "1"});
    if (voicePicker.value) options.set("voice", voicePicker.value);
    const socket = bufferedTurns
        ? bufferedTurn(voicePicker.value, session.recent)
        : new WebSocket(`ws://${location.host}/live-turn?${options}`);
    socket.binaryType = "arraybuffer";
    const turn = {
        socket, player: replyPlayer(), pending: session.preRoll, frames: session.preRoll.length,
        quiet: 0, ending: false,
    };
    session.preRoll = [];
    session.turn = turn;
    session.phase = "speaking";
    voicePicker.disabled = true;
    statusLine.textContent = "話を聞き取っています。";
    turn.timeout = setTimeout(() => {
        if (conversation === session && session.turn === turn) {
            stopConversation("返答に時間がかかっています。もう一度会話を始めてください。");
        }
    }, 45000);
    socket.onopen = () => {
        for (const frame of turn.pending) socket.send(frame);
        turn.pending = [];
        if (session.phase === "waiting") socket.send("stop");
    };
    socket.onmessage = ({data}) => {
        if (conversation !== session || session.turn !== turn || turn.ending) return;
        try {
            if (data instanceof ArrayBuffer) {
                turn.player.playPCM(data);
                return;
            }
            const message = JSON.parse(data);
            if (message.prompt !== undefined) {
                document.querySelector("#prompt").textContent = message.prompt;
                document.querySelector("#answer").textContent = message.answer;
                const exchange = {prompt: message.prompt, answer: message.answer};
                session.recent = [...session.recent.slice(-2), exchange];
                session.summary?.turns.push(exchange);
            }
            if (message.done || message.error || message.audio) finishTurn(session, turn, message);
        } catch {
            stopConversation("返答音声を再生できませんでした。");
        }
    };
    socket.onclose = () => {
        if (conversation === session && session.turn === turn && !turn.ending) {
            stopConversation("会話の接続が切れました。もう一度お試しください。");
        }
    };
}

async function finishTurn(session, turn, message) {
    turn.ending = true;
    clearTimeout(turn.timeout);
    session.phase = "waiting";
    micEnabled(session, false);
    try {
        if (message.audio) {
            const wav = Uint8Array.from(atob(message.audio), char => char.charCodeAt(0));
            const buffer = await context.decodeAudioData(wav.buffer);
            if (conversation !== session) return;
            turn.player.play(buffer);
        }
        await turn.player.finished();
    } catch {
        if (conversation === session) stopConversation("返答音声を再生できませんでした。");
        return;
    }
    if (conversation !== session) return;
    const noSpeech = message.error?.startsWith("音声を聞き取れませんでした。");
    if (message.error && !noSpeech) {
        stopConversation(message.error);
        return;
    }
    session.turn = undefined;
    session.resumeTimer = setTimeout(() => {
        if (conversation !== session) return;
        session.preRoll = [];
        session.loud = 0;
        session.phase = "listening";
        micEnabled(session, true);
        voicePicker.disabled = false;
        statusLine.textContent = noSpeech ? "聞き取れませんでした。もう一度話しかけてください。" : LISTENING;
    }, 200);
}

button.addEventListener("click", () => conversation ? endConversation() : startConversation());
voicePicker.addEventListener("change", () => localStorage.setItem("conversation-voice", voicePicker.value));
window.addEventListener("pagehide", () => stopConversation());
const voiceConfiguration = loadVoices().catch(console.warn);
