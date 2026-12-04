import base64
import json
import os
import queue
import re
import subprocess
import threading
import time
import traceback

import httpx
import keyboard
import numpy as np
import pyttsx3
import sounddevice as sd
import speech_recognition as sr
import webview
from groq import Groq

# ----------------------------------------------------------------------------
# Configuração
# ----------------------------------------------------------------------------
CONFIG_VOZ = {
    "id_voz": None,
    "velocidade": 175,
    "volume": 1.0,
}

LIMITE_COMPLEMENTAR = 3

SYSTEM_PROMPT = (
    "Responda sempre em português do Brasil, de forma curta e natural. "
    "Não use markdown, listas nem emojis, pois sua resposta será "
    "lida em voz alta."
)

# Cole sua chave NOVA entre as aspas abaixo (gere em console.groq.com/keys).
# Se preferir não deixar no código, defina a variável de ambiente GROQ_API_KEY.
GROQ_API_KEY = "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"

_chave = os.environ.get("GROQ_API_KEY") or GROQ_API_KEY
if not _chave.startswith("gsk_"):
    print(
        "❌ Chave da Groq não configurada. "
        "Edite GROQ_API_KEY no topo do main.py."
    )

client = Groq(
    api_key=_chave,
    http_client=httpx.Client(proxy=None),
)

# ----------------------------------------------------------------------------
# Estado global
# ----------------------------------------------------------------------------
historico_conversa = []
contador_complementar = 0

gravando = False
audio_data = []
samplerate = 16000
channels = 1
janela = None
stream_ativo = False
ultimo_disparo = 0.0

vozes_sistema = []
vozes_prontas = threading.Event()
falando = threading.Event()
fila_fala = queue.Queue()

diretorio_atual = os.path.dirname(os.path.abspath(__file__))
caminho_html = os.path.join(diretorio_atual, "index.html")


# ----------------------------------------------------------------------------
# Helpers de comunicação com a interface
# ----------------------------------------------------------------------------
def js(codigo):
    """Executa JavaScript na janela sem derrubar a thread se algo falhar."""
    if janela is None:
        return
    try:
        janela.evaluate_js(codigo)
    except Exception as e:
        print(f"❌ Erro ao executar JS: {e}")


def status(texto, cor="#10a37f"):
    js(f"window.atualizarStatus({json.dumps(texto)}, {json.dumps(cor)})")


def enviar_para_tela_com_seguranca(texto, remetente):
    base64_texto = base64.b64encode(texto.encode("utf-8")).decode("utf-8")
    js(
        f"window.injetarMensagemSegura('{base64_texto}', "
        f"{json.dumps(remetente)})"
    )


# ----------------------------------------------------------------------------
# Voz (TTS)
# O engine do pyttsx3 é criado e usado na MESMA thread (a do worker),
# senão no Windows ele trava ou fala só uma vez.
# ----------------------------------------------------------------------------
def escolher_voz_padrao():
    for v in vozes_sistema:
        nome = v["nome"].lower()
        if any(k in nome for k in ("portug", "brasil", "brazil", "pt-br")):
            return v["id"]
    return vozes_sistema[0]["id"] if vozes_sistema else None


def limpar_para_fala(texto):
    """Tira markdown e símbolos que o sintetizador lê em voz alta
    ou engasga."""
    texto = re.sub(r"[*_`#>~|]+", " ", texto)
    texto = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", texto)
    texto = re.sub(r"\s+", " ", texto)
    return texto.strip()


def falar_pyttsx3(texto):
    """Cria um engine NOVO a cada fala
    (reaproveitar o engine deixa o Windows mudo)."""
    engine = pyttsx3.init()
    try:
        if CONFIG_VOZ["id_voz"]:
            engine.setProperty("voice", CONFIG_VOZ["id_voz"])
        engine.setProperty("rate", CONFIG_VOZ["velocidade"])
        engine.setProperty("volume", CONFIG_VOZ["volume"])
        engine.say(texto)
        engine.runAndWait()
    finally:
        try:
            engine.stop()
        except Exception:
            pass
        del engine


def falar_powershell(texto):
    """Plano B no Windows: sintetizador do sistema (System.Speech)
    via PowerShell."""
    nome_voz = ""
    for v in vozes_sistema:
        if v["id"] == CONFIG_VOZ["id_voz"]:
            nome_voz = v["nome"].replace("'", "")
            break

    rate = max(-10, min(10, round((CONFIG_VOZ["velocidade"] - 175) / 12)))
    volume = max(0, min(100, int(CONFIG_VOZ["volume"] * 100)))

    script = (
        "[Console]::InputEncoding = [System.Text.Encoding]::UTF8;"
        "Add-Type -AssemblyName System.Speech;"
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        f"$s.Rate = {rate}; $s.Volume = {volume};"
        f"try {{ if ('{nome_voz}') "
        f"{{ $s.SelectVoice('{nome_voz}') }} }} catch {{}};"
        "$t = [Console]::In.ReadToEnd();"
        "$s.Speak($t);"
    )
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    resultado = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        input=texto.encode("utf-8"),
        capture_output=True,
        creationflags=flags,
        timeout=120,
    )
    if resultado.returncode != 0:
        erro = resultado.stderr.decode("utf-8", errors="ignore").strip()
        raise RuntimeError(f"PowerShell falhou: {erro[:200]}")


def falar(texto):
    inicio = time.monotonic()
    try:
        falar_pyttsx3(texto)
        duracao = time.monotonic() - inicio
        # Fala normal leva ~1 s a cada 12 caracteres; muito mais rápido
        # que isso indica que saiu mudo.
        if duracao < max(0.8, len(texto) / 40):
            print(
                f"⚠️  pyttsx3 terminou em {duracao:.1f}s "
                "(suspeito de ter ficado mudo). Usando plano B..."
            )
            falar_powershell(texto)
    except Exception as e:
        print(f"⚠️  pyttsx3 falhou ({e}). Usando plano B...")
        falar_powershell(texto)


def worker_fala():
    # o COM do Windows precisa ser inicializado em cada thread que fala
    try:
        import pythoncom
        pythoncom.CoInitialize()
    except Exception:
        pass

    try:
        engine = pyttsx3.init()
        for v in engine.getProperty("voices"):
            vozes_sistema.append({"id": v.id, "nome": v.name})
        CONFIG_VOZ["id_voz"] = escolher_voz_padrao()
        try:
            engine.stop()
        except Exception:
            pass
        del engine
        print(
            f"🗣️  {len(vozes_sistema)} voz(es) encontrada(s). "
            f"Padrão: {CONFIG_VOZ['id_voz']}"
        )
    except Exception as e:
        print(f"❌ Erro ao listar as vozes: {e}")

    vozes_prontas.set()

    while True:
        texto = fila_fala.get()
        if texto is None:
            fila_fala.task_done()
            break
        try:
            falando.set()
            texto_limpo = limpar_para_fala(texto)
            print(f"🔊 Falando: {texto_limpo[:60]}...")
            if texto_limpo:
                falar(texto_limpo)
            print("🔊 Fala concluída")
        except Exception as e:
            traceback.print_exc()
            print(f"❌ Erro ao sintetizar voz: {e}")
        finally:
            falando.clear()
            fila_fala.task_done()


def reiniciar_estado():
    """Zera histórico e contador e descarta falas pendentes."""
    global historico_conversa, contador_complementar
    historico_conversa = []
    contador_complementar = 0
    try:
        while True:
            fila_fala.get_nowait()
            fila_fala.task_done()
    except queue.Empty:
        pass


# ----------------------------------------------------------------------------
# Ponte JS -> Python
# ----------------------------------------------------------------------------
class MinhaPonte:
    def atualizar_configuracoes_voz(self, id_voz, velocidade, volume):
        CONFIG_VOZ["id_voz"] = id_voz
        CONFIG_VOZ["velocidade"] = int(velocidade)
        CONFIG_VOZ["volume"] = float(volume)
        return True

    def reiniciar_conversa_backend(self):
        reiniciar_estado()
        return True

    def alternar_gravacao(self):
        # chamado pela tela; executa em thread para não bloquear o JS
        threading.Thread(target=activar_assistente, daemon=True).start()
        return True


# ----------------------------------------------------------------------------
# Áudio + IA
# ----------------------------------------------------------------------------
def callback(indata, frames, time_info, status_stream):
    if gravando:
        audio_data.append(indata.copy())


def processar_audio_e_ia(audio_final):
    global contador_complementar
    pergunta_adicionada = False
    try:
        status("Processando áudio...", "#f1c40f")

        mono = audio_final.reshape(-1)
        dados_audio = (
            (np.clip(mono, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
        )
        audio_obj = sr.AudioData(dados_audio, samplerate, 2)

        texto = sr.Recognizer().recognize_google(
            audio_obj, language="pt-BR"
        )
        print(f"📝 Você disse: {texto}")

        enviar_para_tela_com_seguranca(texto, "user")
        status("IA pensando...", "#3498db")

        historico_conversa.append({"role": "user", "content": texto})
        pergunta_adicionada = True

        resposta = client.chat.completions.create(
            model="openai/gpt-oss-20b",
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT}
            ] + historico_conversa,
        )

        texto_da_ia = resposta.choices[0].message.content
        if not texto_da_ia:
            raise ValueError("A IA devolveu uma resposta vazia")
        print(f"🤖 IA respondeu: {texto_da_ia}")
        historico_conversa.append(
            {"role": "assistant", "content": texto_da_ia}
        )

        enviar_para_tela_com_seguranca(texto_da_ia, "bot")

        if len(historico_conversa) > 2:
            contador_complementar += 1

        limite_atingido = contador_complementar >= LIMITE_COMPLEMENTAR

        js(
            f"window.atualizarFluxoInterface({contador_complementar}, "
            f"{'true' if limite_atingido else 'false'})"
        )
        if limite_atingido:
            status(
                "Limite atingido. O próximo INSERT inicia uma nova conversa.",
                "#f1c40f",
            )
        else:
            status("Aguardando ação...", "#95a5a6")

        fila_fala.put(texto_da_ia)

    except sr.UnknownValueError:
        print("⚠️  O Google não conseguiu entender o áudio.")
        status("Não entendi o áudio. Tente de novo.", "#e74c3c")
    except sr.RequestError as e:
        print("\n❌ ERRO NO RECONHECIMENTO DE VOZ:", e)
        status("Sem conexão com o reconhecimento de voz.", "#e74c3c")
    except Exception as erro_api:
        traceback.print_exc()
        print("\n❌ ERRO NO FLUXO COMPLETO:", erro_api)
        # remove a pergunta "pendurada" para não quebrar o histórico
        if (
            pergunta_adicionada
            and historico_conversa
            and historico_conversa[-1]["role"] == "user"
        ):
            historico_conversa.pop()
        status("Erro ao carregar resposta.", "#e74c3c")


def activar_assistente():
    global gravando, audio_data, ultimo_disparo

    # debounce: ignora disparos repetidos (tecla segurada ou clique duplo)
    agora = time.monotonic()
    if agora - ultimo_disparo < 0.4:
        return
    ultimo_disparo = agora

    print(
        f"⌨️  Acionado | gravando={gravando} "
        f"falando={falando.is_set()}"
    )

    if falando.is_set():
        status("Aguarde a resposta terminar de falar.", "#f1c40f")
        return

    if not stream_ativo:
        status("Microfone indisponível. Veja o erro no terminal.", "#e74c3c")
        return

    if not gravando:
        # passou do limite de perguntas complementares:
        # começa uma conversa nova sozinha
        if contador_complementar >= LIMITE_COMPLEMENTAR:
            reiniciar_estado()
            js("window.reiniciarConversa(false)")
        audio_data = []
        gravando = True
        status("🎤 Gravando áudio...", "#e74c3c")
    else:
        gravando = False

        if audio_data:
            audio_final = np.concatenate(audio_data, axis=0)
            if len(audio_final) < samplerate * 0.3:
                status("Áudio muito curto. Tente de novo.", "#e74c3c")
                return
            pico = float(np.abs(audio_final).max())
            print(
                f"🎙️  Capturado: {len(audio_final) / samplerate:.1f}s "
                f"| pico={pico:.4f}"
            )
            if pico < 0.003:
                status(
                    "Microfone sem sinal. Confira se está mudo "
                    "ou se é o dispositivo certo.",
                    "#e74c3c",
                )
                return
            threading.Thread(
                target=processar_audio_e_ia,
                args=(audio_final,),
                daemon=True,
            ).start()
        else:
            status("Nenhum som detectado.", "#e74c3c")


def abrir_microfone():
    """Abre o microfone.

    Tenta 16 kHz e, se o dispositivo não aceitar, usa a taxa nativa dele.
    """
    global samplerate
    try:
        info = sd.query_devices(kind="input")
    except Exception as e:
        print(f"❌ Nenhum microfone de entrada encontrado: {e}")
        return None

    print(f"🎤 Microfone padrão: {info['name']}")
    taxas = [16000, int(info["default_samplerate"])]
    for taxa in dict.fromkeys(taxas):
        try:
            stream = sd.InputStream(
                samplerate=taxa,
                channels=channels,
                callback=callback,
            )
            stream.start()
            samplerate = taxa
            print(f"✅ Microfone aberto a {taxa} Hz")
            return stream
        except Exception as e:
            print(f"⚠️  Falhou a {taxa} Hz: {e}")
    return None


def iniciar_microfone_bg():
    global stream_ativo

    try:
        keyboard.add_hotkey("insert", activar_assistente)
        keyboard.add_hotkey("f9", activar_assistente)
        print("⌨️  Atalhos registrados: INSERT e F9")
    except Exception as e:
        print(f"❌ Erro ao registrar atalhos de teclado: {e}")

    stream = abrir_microfone()
    stream_ativo = stream is not None
    if stream is None:
        return

    try:
        keyboard.wait()
    finally:
        stream.stop()
        stream.close()


def quando_janela_carregar(window):
    vozes_json = json.dumps(vozes_sistema)
    id_atual = json.dumps(CONFIG_VOZ["id_voz"])
    script = f"""
    if (typeof window.carregarVozesDisponiveis === 'function') {{
        window.carregarVozesDisponiveis({vozes_json}, {id_atual});
    }}
    """
    window.evaluate_js(script)


# ----------------------------------------------------------------------------
# Inicialização
# ----------------------------------------------------------------------------
if __name__ == "__main__":
    threading.Thread(target=worker_fala, daemon=True).start()
    vozes_prontas.wait(timeout=10)

    threading.Thread(target=iniciar_microfone_bg, daemon=True).start()

    ponte_api = MinhaPonte()

    janela = webview.create_window(
        title="Meu Aplicativo Desktop",
        url=caminho_html,
        js_api=ponte_api,
        width=1000,
        height=700,
    )

    janela.events.loaded += quando_janela_carregar
    webview.start()
