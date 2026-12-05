import sys
import warnings

# Suppress the pkg_resources deprecation warning from ctranslate2
warnings.filterwarnings("ignore", message="pkg_resources is deprecated as an API.*", category=UserWarning)

# Frozen builds keep the regular Hugging Face model paths offline. Speaker mode
# has a separate explicit model setup path, disabled by --speaker_offline.
# These variables must be set before huggingface_hub / transformers are
# imported anywhere in the process, which is why this lives at the very top.
_speaker_entry = ('--speaker_pipeline' in sys.argv and not any(
    flag in sys.argv for flag in ('--run-worker', '--run-video-worker', '--run-demucs-worker')
))
if getattr(sys, 'frozen', False):
    import os
    os.environ.setdefault('HF_HUB_OFFLINE', '1')
    os.environ.setdefault('TRANSFORMERS_OFFLINE', '1')
    os.environ.setdefault('HF_DATASETS_OFFLINE', '1')

# Tutorial/demo mode (TUTORIAL CONTRACT v1, task-15): --demo suppresses every
# interactive prompt in the caption path. It is detected from raw argv here
# because sub_gen.py parses arguments at import time (sub_gen.py:73) and
# parser_args.py can prompt during that parse, both before main() runs.
import os
if '--demo' in sys.argv:
    os.environ.setdefault('SYNTHALINGUA_DEMO', '1')

# Check if this process is being launched as a worker for subtitle generation
if '--run-worker' in sys.argv:
    try:
        # This branch is for the frozen executable to re-launch itself as a worker.
        # It won't be triggered when running from source because sub_gen.py calls
        # transcribe_worker.py directly in that case.
        from modules.transcribe_worker import main as worker_main

        # Re-arrange sys.argv for the worker's argument parser.
        # Original: [exe_path, '--run-worker', '--arg1', 'val1', ...]
        # New for worker: [exe_path, '--arg1', 'val1', ...]
        # The worker's parser will parse from index 1 onwards.
        sys.argv = [sys.argv[0]] + sys.argv[2:]
        worker_main()
    except Exception as e:
        # Log any errors to stderr for the parent process to capture
        print(f"Worker process failed: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        # Ensure the worker process exits cleanly
        sys.exit(0)

# Check if this process is being launched as a worker for video transcription
if '--run-video-worker' in sys.argv:
    try:
        # This branch is for the frozen executable to re-launch itself as a video worker.
        # It won't be triggered when running from source because video_transcription.py calls
        # video_transcription_worker.py directly in that case.
        from modules.video_translation_ui.video_transcription_worker import main as video_worker_main

        # Re-arrange sys.argv for the video worker's argument parser.
        # Original: [exe_path, '--run-video-worker', '--arg1', 'val1', ...]
        # New for worker: [exe_path, '--arg1', 'val1', ...]
        # The worker's parser will parse from index 1 onwards.
        sys.argv = [sys.argv[0]] + sys.argv[2:]
        video_worker_main()
    except Exception as e:
        # Log any errors to stderr for the parent process to capture
        print(f"Video worker process failed: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        # Ensure the video worker process exits cleanly
        sys.exit(0)

# Check if this process is being launched as a worker for demucs vocal isolation
if '--run-demucs-worker' in sys.argv:
    # Demucs runs inside the frozen executable, so no separate Python
    # environment with demucs installed has to be shipped or created.
    # Unlike the workers above, demucs exit codes matter (they signal
    # unsupported input files and separation failures), so they are preserved
    # instead of always exiting 0.
    exit_code = 0
    try:
        # demucs 4.0.1 calls torch.load without a weights_only argument when
        # loading models from a local repo. PyTorch 2.6 changed that default to
        # True, which makes shipped model checkpoints fail to load. The same
        # relaxation is applied for source builds through
        # modules/demucs_worker.py, so local model repos behave the same in
        # both modes.
        from modules.demucs_worker import relax_torch_load

        relax_torch_load()

        from demucs.separate import main as demucs_main

        # Strip the dispatch flag so demucs sees only its own arguments.
        # Original: [exe_path, '--run-demucs-worker', '--arg1', 'val1', ...]
        # New for demucs: [exe_path, '--arg1', 'val1', ...]
        sys.argv = [sys.argv[0]] + [arg for arg in sys.argv[1:] if arg != '--run-demucs-worker']
        demucs_main()
    except SystemExit as e:
        if isinstance(e.code, int):
            exit_code = e.code
        elif e.code is None:
            exit_code = 0
        else:
            print(f"Demucs worker exited: {e.code}", file=sys.stderr)
            exit_code = 1
    except Exception as e:
        import traceback
        print(f"Demucs worker process failed: {e}", file=sys.stderr)
        traceback.print_exc()
        exit_code = 1
    sys.exit(exit_code)

# Speaker mode dispatches before the regular app imports and their startup work.
if __name__ == '__main__' and _speaker_entry:
    from multiprocessing import freeze_support
    freeze_support()
    if sys.platform.startswith('win'):
        os.environ['PYTHONIOENCODING'] = 'utf-8'
        for stream in (sys.stdout, sys.stderr):
            if stream is not None and hasattr(stream, 'reconfigure'):
                try:
                    stream.reconfigure(encoding='utf-8')
                except (AttributeError, ValueError, OSError):
                    pass
    from modules import parser_args
    from modules.speaker_pipeline import run_from_main
    sys.exit(run_from_main(parser_args.parse_arguments()))

# If not a worker, proceed with normal imports and execution
import os
import torch
import speech_recognition as sr
import whisper
import openvino as ov
from queue import Queue
from tempfile import NamedTemporaryFile
from colorama import Fore, Style, init
import requests
import webbrowser

# Set up proper encoding for Windows to handle Unicode characters
if sys.platform.startswith('win'):
    # Set environment variables for proper UTF-8 handling
    os.environ['PYTHONIOENCODING'] = 'utf-8'

    # The env var only reaches processes spawned from here on. The current
    # process stdout and stderr were already initialized with the console
    # code page (cp1252 on most systems), so anything that prints Unicode,
    # like the about screen art or non English transcripts, dies with a
    # UnicodeEncodeError when output is piped or redirected. Reconfigure
    # the streams to UTF-8. On a real console this is a no op because
    # python already exposes the console as UTF-8 through WriteConsoleW.
    # https://github.com/cyberofficial/Synthalingua/issues/221
    try:
        for stream in (sys.stdout, sys.stderr):
            if stream is not None and hasattr(stream, 'reconfigure'):
                stream.flush()
                stream.reconfigure(encoding='utf-8')
    except (AttributeError, ValueError, OSError):
        # UnsupportedOperation subclasses both ValueError and OSError.
        # If reconfiguring ever fails, fall back to the console code page.
        pass

from modules.audio_handlers import record_callback, handle_mic_calibration
from modules.device_manager import get_microphone_source, list_microphones, detect_sound, setup_device
from modules.file_handlers import load_blacklist, setup_temp_directory, clean_temp_directory, save_transcript, handle_error, cleanup_temp_cookie_file
from modules.BaseWhisper import BaseWhisperModel
from modules.FasterWhisper import FasterWhisperModel
from modules.OpenVINOWhisper import OpenVINOWhisperModel
from modules.transcription_core import TranscriptionCore
from modules.stream_handler import handle_stream_setup
from modules.stream_transcription_module import stop_transcription
from modules.sub_gen import run_sub_gen
from modules import parser_args
from modules.languages import get_valid_languages
from modules import api_backend
from modules.version_checker import check_for_updates
from modules.discord import send_to_discord_webhook, send_startup_notification, send_shutdown_notification
from modules.about import contributors
from modules.sub_gen import run_sub_gen
from modules.srt_fix import fix_srt_file

# =================================================================
# PyInstaller Compatibility Block
# This section is to help PyInstaller find all the hidden modules
# that the 'transformers' library and its ecosystem load dynamically.
# This is the definitive fix for the FileNotFoundError at runtime.
# =================================================================
try:
    # Explicitly import all known speech models to make them visible to PyInstaller
    from transformers.models.auto import modeling_auto
    for model_class in modeling_auto.MODEL_FOR_SPEECH_SEQ_2_SEQ_MAPPING_NAMES.values():
        try:
            # e.g., __import__("transformers.models.whisper.modeling_whisper")
            __import__(f"transformers.models.{model_class.lower()}.modeling_{model_class.lower()}")
        except ImportError:
            pass  # Ignore if a specific model isn't available
except Exception:
    # This block will likely fail if run outside of a build process, which is fine.
    pass
# =================================================================

init()


def main():
    args = parser_args.parse_arguments()

    if args.launchui and not args.portnumber and not args.https:
        args.portnumber = 8000

    if args.speaker_pipeline:
        from modules.speaker_pipeline import run_from_main
        return run_from_main(args)

    # Frozen builds resolve the default models folder next to the executable,
    # so model discovery works no matter which folder the app was launched
    # from (Steam launch options, shortcuts, install scripts, batch files).
    # Source builds keep the relative default, which points at the project's
    # models folder.
    if getattr(sys, 'frozen', False) and args.model_dir == 'models':
        args.model_dir = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), 'models')
        print(f"Frozen build: using models folder at {args.model_dir}")

    # Tutorial/demo mode (TUTORIAL CONTRACT v1, task-15): --demo implies the
    # caption path, and a source run needs the project's models folder so the
    # demo stays offline no matter which cwd it was started from.
    if args.demo:
        if not getattr(sys, 'frozen', False) and args.model_dir == 'models':
            args.model_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'models')
        if not args.makecaptions:
            args.makecaptions = True

    # Early exit conditions
    if len(sys.argv) == 1:
        if getattr(sys, 'frozen', False):
            # A packaged build started with no arguments opens the desktop UI.
            args.desktop = True
        else:
            print("No arguments provided. Please run the script with the --help flag to see a list of available arguments.")
            sys.exit(1)

    # Desktop shell: a native window over the same web interface. It starts its
    # own server, so it returns before the transcription and browser UI paths run.
    if getattr(args, 'desktop', False):
        from modules.desktop_ui import main as desktop_main
        desktop_port = int(args.portnumber) if args.portnumber else None
        desktop_host = getattr(args, 'serverip', '127.0.0.1')
        print(f"Starting the desktop UI (server host {desktop_host})...")
        sys.exit(desktop_main(host=desktop_host, port=desktop_port))

    if args.about:
        from modules.version_checker import ScriptCreator, GitHubRepo
        contributors(ScriptCreator, GitHubRepo)

    # Handle update check and exit if requested
    if args.checkupdate:
        print(f"{Fore.CYAN}Checking for updates...{Style.RESET_ALL}")
        check_for_updates()
        sys.exit(0)

    # Handle bug report generation and exit if requested
    if args.bugreport:
        from modules.bug_report import generate_bug_report
        generate_bug_report()
        sys.exit(0)

    # Handle SRT file fixing and exit if requested
    if args.fixsrt:
        fix_srt_file(args.fixsrt)
        sys.exit(0)

    # Handle microphone listing and exit if requested
    if args.list_microphones:
        list_microphones()
        sys.exit(0)

    # Handle sound detection and exit if requested
    if args.detect_sound:
        detect_sound()
        sys.exit(0)

    # Handle model preloading
    if args.preload is not None:
        # Frozen builds are complete offline packages: every model ships and
        # nothing is ever downloaded. Preloading is a source-build tool.
        if getattr(sys, 'frozen', False):
            print(f"{Fore.RED}--preload is not available in packaged builds.{Style.RESET_ALL}")
            print("Packaged builds ship every model and never download. "
                  "Run preloading from a source build instead.")
            sys.exit(1)

        from modules.model_preloader import preload_models, generate_all_models_spec

        # Set up device for preloading (same as normal operation)
        device = setup_device(args)

        # If preload is used without arguments (empty/whitespace), preload all models
        preload_spec = args.preload.strip() if args.preload else ""
        if not preload_spec:
            print(f"{Fore.CYAN}Preloading all available models...{Style.RESET_ALL}")
            preload_spec = generate_all_models_spec(device)
            print(f"{Fore.CYAN}Generated specification: {preload_spec}{Style.RESET_ALL}")
            print()

        # Set up model directory (create if doesn't exist)
        if not os.path.exists(args.model_dir):
            print("Creating models folder...")
            os.makedirs(args.model_dir)

        # Run preloading
        successful, total = preload_models(
            preload_spec=preload_spec,
            model_dir=args.model_dir,
            device=device,
            compute_type=args.compute_type
        )
        
        # Check if preload is being used standalone (no other operations)
        is_standalone = (
            args.stream is None and 
            args.microphone_enabled is None and 
            not args.makecaptions and 
            not args.launchui
        )
        
        # Only exit if preload is standalone
        if is_standalone:
            if successful == total:
                print(f"{Fore.GREEN}All models cached successfully. You can now run Synthalingua normally.{Style.RESET_ALL}")
                sys.exit(0)
            else:
                print(f"{Fore.YELLOW}Some models failed to cache. Check errors above.{Style.RESET_ALL}")
                sys.exit(1)
        else:
            # Continue to main operation after preloading
            if successful == total:
                print(f"{Fore.GREEN}Models preloaded successfully. Continuing with main operation...{Style.RESET_ALL}\n")
            else:
                print(f"{Fore.YELLOW}Warning: Some models failed to preload. Continuing anyway...{Style.RESET_ALL}\n")

    # Check input sources (skip check for video UI mode)
    if args.stream is None and args.microphone_enabled is None and not args.makecaptions and not args.launchui:
        print("No audio source was set. Please set an audio source.")
        reset_text = Style.RESET_ALL
        input(f"Press {Fore.YELLOW}[enter]{reset_text} to exit.")
        sys.exit("Exiting...")

    if args.stream is not None and args.microphone_enabled is not None:
        print("You can only use one input source. Please only set one input source.")
        reset_text = Style.RESET_ALL
        input(f"Press {Fore.YELLOW}[enter]{reset_text} to exit.")
        sys.exit("Exiting...")

    # Validate silent_detect usage
    if getattr(args, 'silent_detect', False) and not args.makecaptions:
        print(f"{Fore.RED}Error:{Style.RESET_ALL} --silent_detect can only be used with --makecaptions for caption generation.")
        print("Silent detection is not supported for HLS streaming or microphone input.")
        sys.exit("Exiting...")

    # Validate batchmode usage
    if getattr(args, 'batchmode', 1) > 1 and not args.makecaptions:
        print(f"{Fore.RED}Error:{Style.RESET_ALL} --batchmode can only be used with --makecaptions for caption generation.")
        print("Parallel batch processing is not supported for HLS streaming or microphone input.")
        sys.exit("Exiting...")
    
    # Validate adaptive_batch usage
    if getattr(args, 'adaptive_batch', False):
        # Must be used with makecaptions
        if not args.makecaptions:
            print(f"{Fore.RED}Error:{Style.RESET_ALL} --adaptive_batch can only be used with --makecaptions for caption generation.")
            print("Adaptive batch processing is not supported for HLS streaming or microphone input.")
            sys.exit("Exiting...")
        
        # Must use FasterWhisper model source
        if args.model_source != 'fasterwhisper':
            print(f"{Fore.RED}Error:{Style.RESET_ALL} --adaptive_batch requires --model_source fasterwhisper")
            print(f"Current model source: {args.model_source}")
            print("Adaptive batch processing is only compatible with FasterWhisper.")
            sys.exit("Exiting...")
        
        # Device must not be CPU (adaptive batch needs GPU to be useful)
        if args.device and args.device.lower() == 'cpu':
            print(f"{Fore.RED}Error:{Style.RESET_ALL} --adaptive_batch cannot be used with --device cpu")
            print("Adaptive batch processing requires GPU acceleration to allocate jobs between GPU and CPU.")
            print("Without a GPU, all jobs run on CPU anyway, making adaptive batch unnecessary.")
            sys.exit("Exiting...")
    
    # Warn if adaptive_batch overrides batchmode
    if getattr(args, 'adaptive_batch', False) and getattr(args, 'batchmode', 1) > 1:
        print(f"{Fore.YELLOW}Note:{Style.RESET_ALL} --adaptive_batch is enabled, --batchmode value will be ignored.")
        print("Adaptive batch processing will auto-detect optimal GPU/CPU slot allocation.")

    # Check for correct transcription arguments
    if args.stream_transcribe is True and not isinstance(args.stream_transcribe, str):
        # User used --stream_transcribe without a language
        print(f"{Fore.YELLOW}Note:{Style.RESET_ALL} Stream transcribe is set without a target language. Using 'English' as default.")
        args.stream_transcribe = "English"

    # Load blacklist (skip empty lines)
    blacklist = []
    if args.ignorelist:
        print(f"Loaded word filtering list from: {args.ignorelist}")
        blacklist = [word for word in load_blacklist(args.ignorelist) if word]
        if blacklist:
            print(f"Loaded blacklist: {blacklist}")

    # Check for updates
    if args.updatebranch != "disable":
        print("\nChecking for updates...")
        try:
            check_for_updates()
        except Exception as e:
            print(f"Error checking for updates: {str(e)}")
            print("Continuing with script...\n\n")

    # Initialize recording components
    data_queue = Queue()
    recorder = sr.Recognizer()
    recorder.energy_threshold = args.energy_threshold
    recorder.dynamic_energy_threshold = False

    # Set up device (CPU/CUDA/iGPU/dGPU/NPU)
    device = setup_device(args)
    if args.model_source == "openvino":
        device_name = ov.Core().get_property(device, "FULL_DEVICE_NAME")
        print(f"Using device: {device_name}")
    else:
        print(f"Using device: {device}")

    # Set up audio source
    source_calibration = None
    source_listening = None
    if args.microphone_enabled:
        try:
            source_calibration, source_listening, mic_name = get_microphone_source(args)
            handle_mic_calibration(recorder, source_calibration, args)
        except ValueError as e:
            print("Error: Unable to initialize microphone. Check your microphone settings and permissions.")
            print(f"Error details: {str(e)}")
            sys.exit(1)

    # Validate languages (normalize to lowercase)
    valid_languages = [lang.lower() for lang in get_valid_languages()]
    if args.language and args.language.lower() not in valid_languages:
        print("Invalid language. Please choose a valid language from the list below:")
        print(valid_languages)
        return

    if args.transcribe and not args.target_language:
        print("Transcribe is set but no target language is set. Please set a target language.")
        return
    elif args.transcribe and args.target_language and args.target_language.lower() not in valid_languages:
        print("Invalid target language. Please choose a valid language from the list below:")
        print(valid_languages)
        return

    # Adjust phrase timeout for Discord webhook
    if args.microphone_enabled and args.phrase_timeout > 1 and args.discord_webhook:
        print(f"{Fore.RED}WARNING{Style.RESET_ALL}: phrase_timeout is set to {args.phrase_timeout} seconds. Setting to 1 second to avoid multiple webhook messages.")
        args.phrase_timeout = 1

    # Set up model directory
    if not os.path.exists(args.model_dir):
        print("Creating models folder...")
        os.makedirs(args.model_dir)    # Configure model
    # Use stream_language for model selection if in stream mode
    model_language = args.stream_language if args.stream else args.language
    model = parser_args.set_model_by_ram(args.ram, model_language)
    
    # Only load model if not using makecaptions AND not launching video UI
    # Video UI and makecaptions load models on-demand when processing starts
    if not args.makecaptions and not args.launchui:
        if args.model_source == "fasterwhisper":
            audio_model = FasterWhisperModel(model, device=device, download_root=args.model_dir, compute_type=args.compute_type)
        elif args.model_source == "openvino":
            audio_model = OpenVINOWhisperModel(model, device=device, download_root=args.model_dir, compute_type=args.compute_type)
        elif args.model_source == "whisper":
            audio_model = BaseWhisperModel(model, device=device, download_root=args.model_dir)
        else:
            ValueError(f"{args.model_source} is not a valid model source")
        
        print(f"Using {args.model_source} model: {model}")
    elif args.launchui:
        print(f"Video UI mode: Model will load when processing starts")

    video_player_opened = False

    # Set up API backend if needed
    if args.portnumber or args.https:
        host = getattr(args, 'serverip', '127.0.0.1')
        if args.portnumber and args.https:
            print(f"Starting web servers on {host} (HTTP {args.portnumber}, HTTPS {args.https})...")
            print(f"Access the web interface at: http://{host}:{args.portnumber} or https://{host}:{args.https}")
        elif args.portnumber:
            print(f"Starting HTTP web server on {host}:{args.portnumber}...")
            print(f"Access the web interface at: http://{host}:{args.portnumber}")
        elif args.https:
            print(f"Starting HTTPS web server on {host}:{args.https}...")
            print(f"Access the web interface at: https://{host}:{args.https}")
        
        api_backend.flask_server(operation="start", portnumber=args.portnumber, https_port=args.https, host=host, debug=args.debug, model_dir=args.model_dir, keep_temp=getattr(args, 'keep_temp', False))

        if args.launchui:
            server_thread = getattr(api_backend, 'server_thread', None)
            if server_thread and hasattr(server_thread, 'startup_complete'):
                server_thread.startup_complete.wait(timeout=10)
            if server_thread and getattr(server_thread, 'port', None):
                args.portnumber = server_thread.port

        # If launching the video UI and a local video was provided via CLI, create a
        # server-side session for it. The fast path hands the on-disk path straight
        # to the server (no file copy); the fallback streams the file through the
        # /upload endpoint exactly like a browser upload.
        try:
            if args.launchui and getattr(args, 'video_input', None):
                # Wait briefly for the server thread to publish startup messages
                server_thread = getattr(api_backend, 'server_thread', None) or getattr(api_backend, 'https_server_thread', None)
                if server_thread and hasattr(server_thread, 'startup_complete'):
                    server_thread.startup_complete.wait(timeout=10)

                video_path = os.path.abspath(args.video_input)

                if not os.path.exists(video_path):
                    print(f"--video_input file not found: {video_path}")
                else:
                    resp = None

                    # Fast path: pass the local path to the server directly.
                    # The endpoint only accepts loopback callers, no file copy
                    # happens, and the CLI can wait out format conversion.
                    create_candidates = []
                    if args.portnumber:
                        create_candidates.append((f"http://127.0.0.1:{args.portnumber}/api/video/create_from_path", True))
                    if args.https:
                        create_candidates.append((f"https://127.0.0.1:{args.https}/api/video/create_from_path", False))

                    if create_candidates:
                        print("Preparing video for the player (this can take a while for formats that need conversion)...")

                    for url, verify in create_candidates:
                        try:
                            resp = requests.post(
                                url,
                                json={'path': video_path},
                                timeout=7200,
                                verify=verify
                            )
                        except Exception as e:
                            print(f"Direct session creation failed ({url}): {e}")
                            resp = None

                        if resp is not None and resp.status_code == 200:
                            break

                    # Fallback: stream the file through the upload endpoint like a browser.
                    # Used when the fast path is unavailable (older server, non-loopback bind).
                    if resp is None or resp.status_code != 200:
                        tried = []
                        def try_upload(url, verify=True):
                            try:
                                with open(video_path, 'rb') as vf:
                                    files = {'video': (os.path.basename(video_path), vf)}
                                    return requests.post(url, files=files, timeout=30, verify=verify)
                            except Exception as e:
                                tried.append((url, str(e)))
                                return None

                        upload_candidates = []
                        if args.portnumber:
                            upload_candidates.append((f"http://{host}:{args.portnumber}/api/video/upload", True))
                        if args.https:
                            upload_candidates.append((f"https://{host}:{args.https}/api/video/upload", False))

                        resp = None
                        for url, verify in upload_candidates:
                            resp = try_upload(url, verify=verify)
                            if resp is None:
                                # If a connection error occurred, try the next protocol/port
                                continue
                            # If request succeeded or returned HTTP error, stop trying others
                            break

                        # If no response object, print reasons
                        if resp is None:
                            print("Failed to upload video to UI. Attempts:")
                            for u, err in tried:
                                print(f" - {u}: {err}")

                    if resp is not None and resp.status_code == 200:
                        try:
                            session_id = resp.json().get('session_id')
                            print(f"Video loaded into the UI. Session ID: {session_id}")
                            # Determine protocol/port from the URL that worked
                            used_url = resp.url.rsplit('/api/video/', 1)[0]
                            player_url = f"{used_url}/video_player.html?session={session_id}"
                            print(f"Open the player at: {player_url}")
                            try:
                                video_player_opened = webbrowser.open(player_url)
                            except Exception:
                                pass
                        except Exception:
                            print("Video was loaded but could not parse the server response.")
                    elif resp is not None:
                        print(f"Failed to load video into the UI ({resp.status_code}): {resp.text[:300]}")
        except Exception as e:
            print(f"Auto-load helper failed: {e}")

    if args.launchui and not video_player_opened:
        host = getattr(args, 'serverip', '127.0.0.1')
        browser_host = '127.0.0.1' if host in ('0.0.0.0', '::') else host
        if ':' in browser_host and not browser_host.startswith('['):
            browser_host = f'[{browser_host}]'
        if args.portnumber:
            player_url = f"http://{browser_host}:{args.portnumber}/video_player.html"
        elif args.https:
            https_thread = getattr(api_backend, 'https_server_thread', None)
            https_port = getattr(https_thread, 'port', args.https)
            player_url = f"https://{browser_host}:{https_port}/video_player.html"
        else:
            print("The video player server did not start. Check the startup messages above.")
            player_url = None
        if player_url:
            print(f"Open the player at: {player_url}")
            try:
                video_player_opened = webbrowser.open(player_url)
            except Exception:
                video_player_opened = False
            if not video_player_opened:
                print("The browser did not open automatically. Paste the player URL into your browser.")
    
    # Set up temporary directory
    temp_dir = setup_temp_directory()

    # Initialize webhook
    webhook_url = args.discord_webhook if args.discord_webhook else None
    if webhook_url:
        translation_status = args.translate
        model_info = f"{args.ram} model"
        # Include stream source if available
        stream_source = args.stream if args.stream else None
        send_startup_notification(webhook_url, model_info, translation_status, stream_source)    # Handle caption generation
    # Tutorial / guided demo run (TUTORIAL CONTRACT v1, task-15): transcribe
    # the bundled sample offline with every prompt suppressed and exit 0.
    # The UI reaches this same path through run_manager's "tutorial" mode,
    # which passes --demo plus explicit paths, so both entries share it.
    if args.demo:
        if getattr(sys, 'frozen', False):
            demo_base_dir = os.path.dirname(os.path.abspath(sys.executable))
        else:
            demo_base_dir = os.path.dirname(os.path.abspath(__file__))
        demo_sample = os.path.join(demo_base_dir, "DemoTTS.mp3")
        if not os.path.isfile(demo_sample):
            print(f"{Fore.RED}Demo sample not found: {demo_sample}{Style.RESET_ALL}")
            sys.exit(1)
        demo_output_dir = args.file_output or os.path.join(
            os.environ.get("APPDATA") or os.path.expanduser("~"), "Synthalingua", "tutorial"
        )
        os.makedirs(demo_output_dir, exist_ok=True)
        # Force the shipped model (TUTORIAL CONTRACT v1): the demo must run
        # fully offline from the models that ship with the build, never from
        # a relative path. run_sub_gen reads sub_gen's own argparse namespace
        # (parsed at import time, sub_gen.py:73), so both namespaces are set
        # here and must agree.
        if getattr(sys, 'frozen', False):
            args.model_dir = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), 'models')
        else:
            args.model_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'models')
        args.model_source = 'fasterwhisper'
        args.ram = '2gb'
        args.language = 'English'
        from modules import sub_gen as _demo_sub_gen
        _demo_sub_gen.args.model_dir = args.model_dir
        _demo_sub_gen.args.model_source = args.model_source
        _demo_sub_gen.args.ram = args.ram
        _demo_sub_gen.args.language = args.language
        demo_output_name = args.file_output_name or "DemoTTS"
        run_sub_gen(demo_sample, demo_output_name, demo_output_dir)
        print(f"{Fore.GREEN}Demo captions saved to {os.path.join(demo_output_dir, demo_output_name + '.srt')}{Style.RESET_ALL}")
        sys.exit(0)

    if args.makecaptions:
        if args.file_output_name is None:
            args.file_output_name = "filename"
        
        # Check if compare mode is enabled
        if args.makecaptions == "compare":
            # Run through all RAM options from 11gb-v3 backwards
            ram_options = ["1gb", "2gb", "3gb", "6gb", "7gb", "11gb-v2", "11gb-v3"]
            original_ram = args.ram  # Save original RAM setting            
            print(f"Compare mode enabled - generating captions with all RAM models...")
            print(f"Output files will be saved to: {args.file_output}")
            print(f"Base filename: {args.file_output_name}")
            print()
            
            for i, ram_option in enumerate(ram_options):
                print(f"[{i+1}/{len(ram_options)}] Processing with {ram_option} model...")
                args.ram = ram_option  # Temporarily change RAM setting                # Create unique output filename for each model
                model_output_name = f"{args.file_output_name}.{ram_option}"
                
                try:
                    run_sub_gen(args.file_input, model_output_name, args.file_output, ram_setting=ram_option)
                    print(f"Completed {ram_option} model - saved as '{model_output_name}'")
                    print(" Model unloaded, VRAM/RAM freed for next model")
                except Exception as e:
                    print(f"Error with {ram_option} model: {e}")
                    print(f"Continuing with next model...")
                
                print()
            
            args.ram = original_ram  # Restore original RAM setting
            print("Compare mode completed! Check your output folder for all caption files.")
            print("Tip: Compare the different files to choose the best quality for your needs.")
        else:
            # Standard single model caption generation
            run_sub_gen(args.file_input, args.file_output_name, args.file_output or "./")
        
        print("Press enter to exit...")
        input()
        print("Exiting...")
        sys.exit(0)

    # Exit here if launching video UI (no streaming/microphone setup needed)
    if args.launchui:
        print("Video UI server is now running. Use the web interface to process videos.")
        print("Press Ctrl+C to stop the server (or delete the server.pid file).")
        try:
            # Keep the server running until interrupted or the PID file is
            # deleted (the PID file deletion is the force-shutdown mechanism:
            # the watchdog sets api_backend.force_shutdown_flag, and exiting
            # the main thread takes the whole process down with it).
            # api_backend is imported at module level (line 98).
            while True:
                import time
                time.sleep(1)
                if getattr(api_backend, 'force_shutdown_flag', False):
                    print("\nPID file removed - shutting down video UI server...")
                    break
        except KeyboardInterrupt:
            print("\nShutting down video UI server...")
        sys.exit(0)

    # Set up stream if needed
    stream_thread = None
    if args.stream:
        print(f"Stream mode enabled. Using stream: {args.stream}")
        stream_thread = handle_stream_setup(args, audio_model, temp_dir, webhook_url)
    
    # Start microphone listening if enabled
    if args.microphone_enabled:
        try:
            print(f"Microphone set to: {mic_name}")            # Set up background listening without context manager
            recorder.listen_in_background(source_listening, lambda r, a: record_callback(r, a, data_queue),
                                    phrase_time_limit=args.record_timeout)
        except AssertionError as e:
            print("Error: Unable to initialize microphone. Check your microphone settings and permissions.")
            print(f"Error details: {str(e)}")
            sys.exit(1)

    print("Model loaded.\n")
    print(f"Using {model} model.")

    args.model = model  # Add the model name to args
    transcription_core = TranscriptionCore(args, device, audio_model, blacklist, temp_dir)

    # Start the background processing queue
    transcription_core.start_queue_processing()

    try:        # Main processing loop
        while True:
            if not transcription_core.process_audio(data_queue, source_listening):
                break

    except KeyboardInterrupt:
        print("\nCtrl+C detected - Shutting down...")
        
        # Stop the background processing queue
        transcription_core.stop_queue_processing()
        
        if args.stream:
            print("Stopping stream transcription...")
            stop_transcription()
            clean_temp_directory(temp_dir, keep_temp=getattr(args, 'keep_temp', False))
        
        # Clean up any temporary cookie files
        if hasattr(args, '_temp_cookie_files'):
            for temp_cookie_file in args._temp_cookie_files:
                cleanup_temp_cookie_file(temp_cookie_file)
        
        if webhook_url:
            print("Sending shutdown notification to Discord...")
            send_shutdown_notification(webhook_url)
        
        if args.save_transcript:
            print("Saving transcript...")
            save_transcript(transcription_core.transcription, args)
            
        if args.portnumber:
            print("Shutting down web server...")
            api_backend.kill_server()

        print("Shutdown complete!")
        sys.exit(0)

    except Exception as e:
        # Stop the background processing queue on any error
        transcription_core.stop_queue_processing()
        is_keyboard_interrupt = handle_error(e, webhook_url)
        if is_keyboard_interrupt:
            sys.exit(0)

try:
    from multiprocessing import freeze_support
except ImportError:
    freeze_support = None


if __name__ == "__main__":
    if freeze_support:
        freeze_support()
    main()
