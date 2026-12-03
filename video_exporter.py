"""
video_exporter.py - Motor de Exportação de Vídeo por Áudio do Pytuber Studio.

Gera vídeos animados (Chroma Key MP4 ou QuickTime com fundo transparente Alpha MOV)
sincronizando automaticamente os movimentos da boca, respiração, oscilação e piscadas
do avatar com um arquivo de áudio enviado pelo usuário.
"""

import os
import sys
import math
import time
import random
import shutil
import threading
import subprocess
import numpy as np
import pygame

from updater import resource_path


# Formatos de saída suportados
EXPORT_FORMAT_CHROMA_MP4 = "chroma_mp4"
EXPORT_FORMAT_MOV_PRORES = "mov_prores4444"
EXPORT_FORMAT_MOV_QTRLE = "mov_qtrle"

EXPORT_FORMATS = [
    {
        "id": EXPORT_FORMAT_CHROMA_MP4,
        "label": "Chroma Key (.mp4)",
        "short": "Chroma MP4",
        "ext": ".mp4",
        "alpha": False,
        "desc": "H.264 com fundo Chroma Key sólido (leve e universal)",
    },
    {
        "id": EXPORT_FORMAT_MOV_PRORES,
        "label": "QuickTime ProRes 4444 (.mov)",
        "short": "MOV ProRes",
        "ext": ".mov",
        "alpha": True,
        "desc": "Fundo transparente (Alpha) - Premiere, Resolve, After Effects",
    },
    {
        "id": EXPORT_FORMAT_MOV_QTRLE,
        "label": "QuickTime Animation (.mov)",
        "short": "MOV RLE",
        "ext": ".mov",
        "alpha": True,
        "desc": "Fundo transparente (Alpha) sem perdas - mais compacto p/ 2D",
    },
]


class ExportStatus:
    IDLE = "IDLE"
    ANALYZING = "ANALYZING"
    RENDERING = "RENDERING"
    FINALIZING = "FINALIZING"
    DONE = "DONE"
    CANCELLED = "CANCELLED"
    ERROR = "ERROR"


class VideoExportState:
    """Mantém o estado compartilhado e thread-safe da exportação de vídeo."""

    def __init__(self):
        self.status = ExportStatus.IDLE
        self.progress = 0.0          # 0.0 a 1.0
        self.current_frame = 0
        self.total_frames = 0
        self.output_path = ""
        self.error_message = ""
        self.status_text = ""
        self.elapsed_seconds = 0.0
        self.cancel_event = threading.Event()
        self.lock = threading.Lock()

    def reset(self):
        with self.lock:
            self.status = ExportStatus.IDLE
            self.progress = 0.0
            self.current_frame = 0
            self.total_frames = 0
            self.output_path = ""
            self.error_message = ""
            self.status_text = ""
            self.elapsed_seconds = 0.0
            self.cancel_event.clear()

    def update(self, **kwargs):
        with self.lock:
            for k, v in kwargs.items():
                if hasattr(self, k):
                    setattr(self, k, v)

    def snapshot(self):
        with self.lock:
            return {
                "status": self.status,
                "progress": self.progress,
                "current_frame": self.current_frame,
                "total_frames": self.total_frames,
                "output_path": self.output_path,
                "error_message": self.error_message,
                "status_text": self.status_text,
                "elapsed_seconds": self.elapsed_seconds,
            }

    def request_cancel(self):
        self.cancel_event.set()


def find_ffmpeg():
    """
    Localiza o executável do FFmpeg no sistema ou embutido no aplicativo.
    Retorna o caminho completo ou None se não encontrado.
    """
    # 1. Verifica FFmpeg embutido no diretório da aplicação / bundle PyInstaller
    bundled_candidates = [
        resource_path("ffmpeg.exe"),
        resource_path(os.path.join("bin", "ffmpeg.exe")),
        resource_path(os.path.join("static", "ffmpeg.exe")),
    ]
    for path in bundled_candidates:
        if path and os.path.isfile(path):
            return path

    # 2. Verifica no PATH do sistema
    in_path = shutil.which("ffmpeg")
    if in_path:
        return in_path

    # 3. Tenta via imageio_ffmpeg se instalado
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except Exception:
        pass

    # 4. Verifica locais comuns do Windows (WinGet, Chocolatey, C:\ffmpeg)
    local_app = os.environ.get("LOCALAPPDATA", "")
    common_paths = [
        os.path.join(local_app, "Microsoft", "WinGet", "Links", "ffmpeg.exe"),
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\ProgramData\chocolatey\bin\ffmpeg.exe",
    ]
    for path in common_paths:
        if path and os.path.isfile(path):
            return path

    return None


def _subprocess_creationflags():
    """Evita abrir janela preta de console ao invocar ffmpeg no Windows."""
    if sys.platform == "win32":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def analyze_audio_file(audio_path, sample_rate=44100, ffmpeg_exe=None):
    """
    Decodifica qualquer arquivo de áudio suportado pelo FFmpeg (WAV, MP3, OGG, M4A, FLAC, etc.)
    para PCM float32 mono em memória e retorna metadados + amostras.
    """
    if not audio_path or not os.path.isfile(audio_path):
        raise FileNotFoundError("Arquivo de áudio não encontrado.")

    ffmpeg_bin = ffmpeg_exe or find_ffmpeg()
    if not ffmpeg_bin:
        raise RuntimeError(
            "FFmpeg não encontrado no sistema. Instale o FFmpeg (ex: winget install Gyan.FFmpeg) e tente novamente."
        )

    cmd = [
        ffmpeg_bin,
        "-v", "error",
        "-i", audio_path,
        "-vn",
        "-ac", "1",
        "-ar", str(sample_rate),
        "-f", "f32le",
        "pipe:1",
    ]

    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_subprocess_creationflags(),
    )

    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Erro ao decodificar áudio: {err or 'formato inválido'}")

    raw_bytes = proc.stdout
    if not raw_bytes or len(raw_bytes) < 4:
        raise RuntimeError("O arquivo de áudio está vazio ou não contém trilha sonora.")

    # Garante múltiplo exato de 4 bytes (float32)
    usable_len = (len(raw_bytes) // 4) * 4
    samples = np.frombuffer(raw_bytes[:usable_len], dtype=np.float32)
    duration = len(samples) / float(sample_rate)

    if duration <= 0.01:
        raise RuntimeError("Duração do áudio muito curta para gerar vídeo.")

    return {
        "samples": samples,
        "sample_rate": sample_rate,
        "duration": duration,
        "peak": float(np.max(np.abs(samples))) if len(samples) > 0 else 0.0,
    }


def compute_frame_envelope(samples, sample_rate, fps):
    """
    Calcula o volume RMS por frame de vídeo a partir do array PCM float32.
    Retorna um array numpy float32 de tamanho total_frames com valores em [0.0, 1.0].
    """
    duration = len(samples) / float(sample_rate)
    total_frames = max(1, int(math.ceil(duration * fps)))
    samples_per_frame = sample_rate / float(fps)

    rms_values = np.zeros(total_frames, dtype=np.float32)
    n_samples = len(samples)

    for i in range(total_frames):
        start = int(i * samples_per_frame)
        end = min(n_samples, int((i + 1) * samples_per_frame))
        if end > start:
            chunk = samples[start:end]
            rms_values[i] = float(np.sqrt(np.mean(chunk * chunk)))

    return rms_values


def compute_speaking_mask(rms_values, threshold, fps, hold_ms=65):
    """
    Converte os valores RMS por frame em um array booleano (boca aberta / fechada)
    com pequeno tempo de retenção (hold) para evitar tremidas artificiais entre sílabas.
    """
    total_frames = len(rms_values)
    speaking = np.zeros(total_frames, dtype=bool)
    hold_frames = max(1, int(round((hold_ms / 1000.0) * fps)))
    remaining_hold = 0

    for i in range(total_frames):
        if rms_values[i] >= threshold:
            speaking[i] = True
            remaining_hold = hold_frames
        elif remaining_hold > 0:
            speaking[i] = True
            remaining_hold -= 1
        else:
            speaking[i] = False

    return speaking


def _generate_blink_mask(total_frames, fps, enabled=True, seed=42):
    """Gera uma sequência natural de piscadas ao longo da duração do vídeo."""
    blinking = np.zeros(total_frames, dtype=bool)
    if not enabled or total_frames <= 0:
        return blinking

    rng = random.Random(seed)
    blink_duration_frames = max(2, int(round(0.12 * fps)))
    t = rng.uniform(1.8, 4.5)
    duration = total_frames / float(fps)

    while t < duration:
        start_f = int(round(t * fps))
        end_f = min(total_frames, start_f + blink_duration_frames)
        if start_f < total_frames:
            blinking[start_f:end_f] = True
        t += rng.uniform(2.2, 5.8)

    return blinking


def _remove_soft_edges_surface(img):
    """Transforma bordas semitransparentes em sólidas quando 'Contorno Sólido' está ativo."""
    if img.get_flags() & pygame.SRCALPHA:
        alpha_array = pygame.surfarray.pixels_alpha(img)
        alpha_array[alpha_array < 127] = 0
        alpha_array[alpha_array >= 127] = 255
        del alpha_array
    return img


def _get_default_layer(category):
    if category in ["chapéus", "acessórios", "maquiagem", "objetos_de_cena", "cor_dos_olhos"]:
        return "frente"
    elif category in ["casacos", "camisas", "calças"]:
        return "meio"
    return "frente"


def prepare_render_bundle(config, images_dict, wardrobe_images_dict, base_width=1280, base_height=720):
    """
    Cria uma cópia independente em software (SRCALPHA) dos sprites e metadados na thread principal,
    garantindo 100% de segurança para renderização em segundo plano sem competir com a janela Pygame.
    """
    import copy

    cfg_copy = copy.deepcopy(config)
    base_imgs = {}
    for key in ["char", "eyes_open", "eyes_closed", "mouth_open"]:
        surf = images_dict.get(key)
        if surf is not None:
            soft = pygame.Surface(surf.get_size(), pygame.SRCALPHA)
            soft.blit(surf, (0, 0))
            base_imgs[key] = soft
        else:
            base_imgs[key] = None

    # Pré-escala acessórios ativos do guarda-roupa uma única vez para máxima velocidade
    w_imgs = {}
    for w_item in cfg_copy.get("wardrobe", []):
        if w_item.get("active") and w_item["id"] in wardrobe_images_dict:
            src = wardrobe_images_dict[w_item["id"]]
            scale = w_item.get("scale", 1.0)
            if scale != 1.0:
                sw, sh = src.get_size()
                scaled = pygame.transform.smoothscale(
                    src, (max(1, int(sw * scale)), max(1, int(sh * scale)))
                )
            else:
                scaled = src
            soft = pygame.Surface(scaled.get_size(), pygame.SRCALPHA)
            soft.blit(scaled, (0, 0))
            w_imgs[w_item["id"]] = soft

    return {
        "config": cfg_copy,
        "images": base_imgs,
        "wardrobe_images": w_imgs,
        "base_width": base_width,
        "base_height": base_height,
    }


def _render_avatar_frame(
    target_surf,
    comp_surf,
    bundle,
    is_speaking,
    is_blinking,
    anim_offset=(0, 0),
    transparent_bg=False,
    bg_color=(0, 255, 0),
):
    """Renderiza um frame completo do avatar no Surface de destino."""
    cfg = bundle["config"]
    images = bundle["images"]
    w_imgs = bundle["wardrobe_images"]
    offsets = cfg["offsets"]
    base_w = bundle["base_width"]
    base_h = bundle["base_height"]

    if transparent_bg:
        target_surf.fill((0, 0, 0, 0))
    else:
        target_surf.fill((int(bg_color[0]), int(bg_color[1]), int(bg_color[2]), 255))

    base_char_center = (base_w // 2 + offsets["char"][0], base_h // 2 + offsets["char"][1])
    anim_char_center = (base_char_center[0] + anim_offset[0], base_char_center[1] + anim_offset[1])

    # Em vídeo transparente (Alpha), preservamos bordas suaves a menos que o usuário tenha hard_edges ativo
    # Em Chroma Key, respeitamos hard_edges exatamente como no modo ao vivo
    is_hard_edges = bool(cfg.get("hard_edges", False)) and (not transparent_bg)
    render_dest = comp_surf if is_hard_edges else target_surf
    if is_hard_edges:
        render_dest.fill((0, 0, 0, 0))

    eyes_are_open = not is_blinking

    def draw_layer_items(layer_target, surf=None, transparent_pass=False):
        if surf is None:
            surf = render_dest
        for w_item in cfg.get("wardrobe", []):
            if not w_item.get("active") or w_item["id"] not in w_imgs:
                continue
            cat = w_item.get("category")
            item_layer = w_item.get("layer", _get_default_layer(cat))
            if item_layer != layer_target:
                continue

            is_transparent_cat = cat in ["objetos_de_cena", "cor_dos_olhos"]
            if is_hard_edges:
                if transparent_pass and not is_transparent_cat:
                    continue
                if not transparent_pass and is_transparent_cat:
                    continue
            else:
                if transparent_pass:
                    continue

            if cat == "cor_dos_olhos" and not eyes_are_open:
                continue

            img = w_imgs[w_item["id"]]
            center_to_use = base_char_center if cat == "objetos_de_cena" else anim_char_center
            item_c = (center_to_use[0] + w_item["offset"][0], center_to_use[1] + w_item["offset"][1])
            surf.blit(img, img.get_rect(center=item_c))

    draw_layer_items("trás")

    if images.get("char"):
        render_dest.blit(images["char"], images["char"].get_rect(center=anim_char_center))

    draw_layer_items("meio")

    eyes_c = (anim_char_center[0] + offsets["eyes"][0], anim_char_center[1] + offsets["eyes"][1])
    if not eyes_are_open and images.get("eyes_closed"):
        render_dest.blit(images["eyes_closed"], images["eyes_closed"].get_rect(center=eyes_c))
    elif eyes_are_open and images.get("eyes_open"):
        render_dest.blit(images["eyes_open"], images["eyes_open"].get_rect(center=eyes_c))

    mouth_c = (anim_char_center[0] + offsets["mouth"][0], anim_char_center[1] + offsets["mouth"][1])
    if is_speaking and images.get("mouth_open"):
        render_dest.blit(images["mouth_open"], images["mouth_open"].get_rect(center=mouth_c))

    draw_layer_items("frente")

    if is_hard_edges:
        final_comp = _remove_soft_edges_surface(render_dest)
        draw_layer_items("trás", target_surf, transparent_pass=True)
        target_surf.blit(final_comp, (0, 0))
        draw_layer_items("meio", target_surf, transparent_pass=True)
        draw_layer_items("frente", target_surf, transparent_pass=True)


def _surface_to_bytes(surf, pixel_format):
    """Compatível com pygame-ce (tobytes) e pygame clássico (tostring)."""
    if hasattr(pygame.image, "tobytes"):
        return pygame.image.tobytes(surf, pixel_format)
    return pygame.image.tostring(surf, pixel_format)


def _build_ffmpeg_command(ffmpeg_bin, width, height, fps, audio_path, output_path, export_format):
    """Monta o comando FFmpeg otimizado para Chroma Key (.mp4) ou QuickTime Transparente (.mov)."""
    is_alpha = export_format in (EXPORT_FORMAT_MOV_PRORES, EXPORT_FORMAT_MOV_QTRLE)
    in_pix_fmt = "rgba" if is_alpha else "rgb24"

    cmd = [
        ffmpeg_bin,
        "-y",
        "-v", "error",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-pix_fmt", in_pix_fmt,
        "-s", f"{width}x{height}",
        "-r", str(fps),
        "-i", "pipe:0",
        "-i", audio_path,
        "-map", "0:v:0",
        "-map", "1:a:0",
    ]

    if export_format == EXPORT_FORMAT_CHROMA_MP4:
        cmd.extend([
            "-c:v", "libx264",
            "-preset", "medium",
            "-crf", "17",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "192k",
            "-movflags", "+faststart",
            "-shortest",
            output_path,
        ])
    elif export_format == EXPORT_FORMAT_MOV_PRORES:
        # Apple ProRes 4444 com canal alfa (yuva444p10le) — padrão da indústria p/ QuickTime transparente
        cmd.extend([
            "-c:v", "prores_ks",
            "-profile:v", "4444",
            "-vendor", "apl0",
            "-bits_per_mb", "8000",
            "-pix_fmt", "yuva444p10le",
            "-alpha_bits", "16",
            "-c:a", "aac",
            "-b:a", "192k",
            "-shortest",
            output_path,
        ])
    elif export_format == EXPORT_FORMAT_MOV_QTRLE:
        # QuickTime Animation (RLE) com canal alfa 32-bit (argb) — sem perdas e leve para 2D
        cmd.extend([
            "-c:v", "qtrle",
            "-pix_fmt", "argb",
            "-c:a", "aac",
            "-b:a", "192k",
            "-shortest",
            output_path,
        ])
    else:
        raise ValueError(f"Formato de exportação desconhecido: {export_format}")

    return cmd


def export_video_async(
    state: VideoExportState,
    render_bundle: dict,
    audio_path: str,
    output_path: str,
    export_format: str = EXPORT_FORMAT_CHROMA_MP4,
    fps: int = 30,
    width: int = 1280,
    height: int = 720,
    threshold: float = 0.025,
    bg_color=(0, 255, 0),
    enable_animations: bool = True,
    enable_blinking: bool = True,
    precomputed_audio: dict = None,
):
    """
    Executa a geração do vídeo animado em uma thread dedicada sem travar a interface gráfica.
    """
    state.reset()
    state.update(
        status=ExportStatus.ANALYZING,
        output_path=output_path,
        status_text="Analisando arquivo de áudio...",
    )

    def _worker():
        start_time = time.time()
        ffmpeg_proc = None
        try:
            ffmpeg_bin = find_ffmpeg()
            if not ffmpeg_bin:
                raise RuntimeError(
                    "FFmpeg não encontrado. Instale com: winget install Gyan.FFmpeg"
                )

            # 1. Decodifica e analisa o áudio
            if precomputed_audio is not None:
                audio_data = precomputed_audio
            else:
                audio_data = analyze_audio_file(audio_path, ffmpeg_exe=ffmpeg_bin)

            if state.cancel_event.is_set():
                state.update(status=ExportStatus.CANCELLED, status_text="Exportação cancelada.")
                return

            samples = audio_data["samples"]
            sample_rate = audio_data["sample_rate"]
            rms_values = compute_frame_envelope(samples, sample_rate, fps)
            speaking_mask = compute_speaking_mask(rms_values, threshold, fps)
            total_frames = len(rms_values)
            blink_mask = _generate_blink_mask(total_frames, fps, enabled=enable_blinking)

            is_alpha = export_format in (EXPORT_FORMAT_MOV_PRORES, EXPORT_FORMAT_MOV_QTRLE)
            pixel_format = "RGBA" if is_alpha else "RGB"

            state.update(
                status=ExportStatus.RENDERING,
                total_frames=total_frames,
                current_frame=0,
                progress=0.0,
                status_text=f"Renderizando 0 / {total_frames} frames...",
            )

            # 2. Prepara superfícies de renderização em software
            base_w = render_bundle["base_width"]
            base_h = render_bundle["base_height"]
            base_canvas = pygame.Surface((base_w, base_h), pygame.SRCALPHA)
            comp_canvas = pygame.Surface((base_w, base_h), pygame.SRCALPHA)
            needs_resize = (width != base_w) or (height != base_h)

            # 3. Inicia o processo FFmpeg recebendo frames via pipe
            cmd = _build_ffmpeg_command(
                ffmpeg_bin, width, height, fps, audio_path, output_path, export_format
            )

            # Garante que o diretório de destino exista
            out_dir = os.path.dirname(os.path.abspath(output_path))
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)

            ffmpeg_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=_subprocess_creationflags(),
            )

            # Cache rápido quando animações contínuas estão desativadas (apenas 4 estados possíveis!)
            static_cache = {}
            smooth_sway_vol = 0.0

            for frame_idx in range(total_frames):
                if state.cancel_event.is_set():
                    break

                is_spk = bool(speaking_mask[frame_idx])
                is_blk = bool(blink_mask[frame_idx])

                if enable_animations:
                    t = frame_idx / float(fps)
                    breath_offset = math.sin(t * 2.5) * 3.0
                    # Suaviza a amplitude de oscilação proporcional ao volume do áudio
                    target_vol = float(rms_values[frame_idx]) if is_spk else 0.0
                    smooth_sway_vol = smooth_sway_vol * 0.65 + target_vol * 0.35
                    if is_spk:
                        # Normaliza volume RMS para ficar na mesma escala visual do modo ao vivo
                        norm_amp = min(12.0, max(2.0, (smooth_sway_vol / max(threshold, 0.005)) * 4.0))
                        sway_offset = math.sin(t * 18.0) * norm_amp
                    else:
                        sway_offset = 0.0
                    anim_offset = (int(round(sway_offset)), int(round(breath_offset)))

                    _render_avatar_frame(
                        base_canvas,
                        comp_canvas,
                        render_bundle,
                        is_speaking=is_spk,
                        is_blinking=is_blk,
                        anim_offset=anim_offset,
                        transparent_bg=is_alpha,
                        bg_color=bg_color,
                    )
                    frame_surf = (
                        pygame.transform.smoothscale(base_canvas, (width, height))
                        if needs_resize
                        else base_canvas
                    )
                    frame_bytes = _surface_to_bytes(frame_surf, pixel_format)
                else:
                    cache_key = (is_spk, is_blk)
                    if cache_key not in static_cache:
                        _render_avatar_frame(
                            base_canvas,
                            comp_canvas,
                            render_bundle,
                            is_speaking=is_spk,
                            is_blinking=is_blk,
                            anim_offset=(0, 0),
                            transparent_bg=is_alpha,
                            bg_color=bg_color,
                        )
                        frame_surf = (
                            pygame.transform.smoothscale(base_canvas, (width, height))
                            if needs_resize
                            else base_canvas
                        )
                        static_cache[cache_key] = _surface_to_bytes(frame_surf, pixel_format)
                    frame_bytes = static_cache[cache_key]

                try:
                    ffmpeg_proc.stdin.write(frame_bytes)
                except BrokenPipeError:
                    break

                # Atualiza progresso a cada 3 frames (ou no último frame)
                if frame_idx % 3 == 0 or frame_idx == total_frames - 1:
                    elapsed = time.time() - start_time
                    prog = (frame_idx + 1) / float(total_frames)
                    state.update(
                        current_frame=frame_idx + 1,
                        progress=min(0.99, prog),
                        elapsed_seconds=elapsed,
                        status_text=f"Renderizando frame {frame_idx + 1} / {total_frames} ({int(prog * 100)}%)",
                    )

            # Fecha stdin para o FFmpeg finalizar o muxing do vídeo + áudio
            if ffmpeg_proc.stdin:
                try:
                    ffmpeg_proc.stdin.close()
                except Exception:
                    pass

            if state.cancel_event.is_set():
                try:
                    ffmpeg_proc.terminate()
                    ffmpeg_proc.wait(timeout=3)
                except Exception:
                    try:
                        ffmpeg_proc.kill()
                    except Exception:
                        pass
                # Remove arquivo incompleto
                if os.path.exists(output_path):
                    try:
                        os.remove(output_path)
                    except Exception:
                        pass
                state.update(status=ExportStatus.CANCELLED, status_text="Exportação cancelada.")
                return

            state.update(
                status=ExportStatus.FINALIZING,
                progress=0.99,
                status_text="Finalizando codificação e sincronizando áudio...",
            )

            _, stderr_data = ffmpeg_proc.communicate()
            if ffmpeg_proc.returncode != 0:
                err_txt = (stderr_data or b"").decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"FFmpeg retornou erro: {err_txt[:180] or ffmpeg_proc.returncode}")

            state.update(
                status=ExportStatus.DONE,
                progress=1.0,
                current_frame=total_frames,
                elapsed_seconds=time.time() - start_time,
                status_text="Vídeo gerado com sucesso!",
            )

        except Exception as e:
            if ffmpeg_proc and ffmpeg_proc.poll() is None:
                try:
                    ffmpeg_proc.kill()
                except Exception:
                    pass
            state.update(
                status=ExportStatus.ERROR,
                error_message=str(e),
                status_text=f"Erro: {str(e)}",
            )

    t = threading.Thread(target=_worker, name="PytuberVideoExporter", daemon=True)
    t.start()
    return t
