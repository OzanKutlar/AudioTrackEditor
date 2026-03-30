import os
import uuid
import shutil
import subprocess
import threading
from flask import Flask, render_template, request, jsonify, send_file

app = Flask(__name__)

OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'outputs')
os.makedirs(OUTPUT_DIR, exist_ok=True)


def check_ffmpeg():
    """Check if ffmpeg is available on PATH."""
    return shutil.which('ffmpeg') is not None


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/pick-file', methods=['POST'])
def pick_file():
    """Open a native file dialog and return the selected file path."""
    result = {'path': None, 'error': None}

    def _pick():
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes('-topmost', True)
            path = filedialog.askopenfilename(
                title='Select an audio file',
                filetypes=[
                    ('Audio files', '*.wav *.mp3 *.ogg *.flac *.m4a *.aac *.wma'),
                    ('All files', '*.*'),
                ]
            )
            root.destroy()
            if path:
                result['path'] = path
        except Exception as e:
            result['error'] = str(e)

    # tkinter must run on a thread (Flask may not be on main thread in debug mode)
    t = threading.Thread(target=_pick)
    t.start()
    t.join(timeout=120)

    if result['error']:
        return jsonify({'error': result['error']}), 500
    if not result['path']:
        return jsonify({'error': 'No file selected.'}), 400

    return jsonify({
        'path': result['path'],
        'filename': os.path.basename(result['path']),
    })


@app.route('/serve-audio')
def serve_audio():
    """Serve a local audio file to the browser for decoding."""
    path = request.args.get('path', '')
    if not path or not os.path.isfile(path):
        return jsonify({'error': 'File not found.'}), 404

    ext = os.path.splitext(path)[1].lower()
    mime_map = {
        '.wav': 'audio/wav',
        '.mp3': 'audio/mpeg',
        '.ogg': 'audio/ogg',
        '.flac': 'audio/flac',
        '.m4a': 'audio/mp4',
        '.aac': 'audio/aac',
        '.wma': 'audio/x-ms-wma',
    }
    mimetype = mime_map.get(ext, 'application/octet-stream')
    return send_file(path, mimetype=mimetype)


@app.route('/export', methods=['POST'])
def export():
    """
    Apply volume automation and mix both tracks using ffmpeg.
    Sections marked as 'cut' are removed from the final output.

    Expected JSON body:
    {
        "pathA": "/full/path/to/track_a.wav",
        "pathB": "/full/path/to/track_b.wav",
        "sections": [
            {"start": 0.0, "end": 5.0, "volumeA": 1.0, "volumeB": 0.3, "cut": false},
            ...
        ]
    }
    """
    if not check_ffmpeg():
        return jsonify({'error': 'ffmpeg is not installed or not found on PATH.'}), 500

    data = request.get_json()
    if not data:
        return jsonify({'error': 'No JSON body provided.'}), 400

    file_a = data.get('pathA', '')
    file_b = data.get('pathB', '')
    sections = data.get('sections', [])

    if not file_a or not file_b:
        return jsonify({'error': 'Both pathA and pathB are required.'}), 400

    if not os.path.isfile(file_a) or not os.path.isfile(file_b):
        return jsonify({'error': 'One or both files not found on disk.'}), 404

    # Separate kept vs cut sections
    kept_sections = [s for s in sections if not s.get('cut', False)]
    has_cuts = any(s.get('cut', False) for s in sections)

    if not kept_sections:
        return jsonify({'error': 'All sections are cut. Nothing to export.'}), 400

    output_id = str(uuid.uuid4())
    output_path = os.path.join(OUTPUT_DIR, f'{output_id}.wav')
    temp_files = []

    try:
        if not has_cuts:
            # ── No cuts: simple volume + mix in one pass ──
            filter_a = _build_volume_filter(sections, 'volumeA')
            filter_b = _build_volume_filter(sections, 'volumeB')

            filter_complex = (
                f"[0:a]{filter_a}[a];"
                f"[1:a]{filter_b}[b];"
                f"[a][b]amix=inputs=2:duration=longest:normalize=0"
            )

            cmd = [
                'ffmpeg', '-y',
                '-i', file_a,
                '-i', file_b,
                '-filter_complex', filter_complex,
                output_path
            ]
            _run_ffmpeg(cmd)
        else:
            # ── Has cuts: mix first, then trim+concat kept segments ──
            intermediate_path = os.path.join(OUTPUT_DIR, f'{output_id}_mix.wav')
            temp_files.append(intermediate_path)

            filter_a = _build_volume_filter(sections, 'volumeA')
            filter_b = _build_volume_filter(sections, 'volumeB')

            filter_complex = (
                f"[0:a]{filter_a}[a];"
                f"[1:a]{filter_b}[b];"
                f"[a][b]amix=inputs=2:duration=longest:normalize=0"
            )

            cmd_mix = [
                'ffmpeg', '-y',
                '-i', file_a,
                '-i', file_b,
                '-filter_complex', filter_complex,
                intermediate_path
            ]
            _run_ffmpeg(cmd_mix)

            # Trim + concat only kept segments
            filter_parts = []
            for i, sec in enumerate(kept_sections):
                start = sec['start']
                end = sec['end']
                filter_parts.append(
                    f"[0:a]atrim=start={start:.4f}:end={end:.4f},asetpts=PTS-STARTPTS[seg{i}]"
                )

            segment_labels = ''.join(f'[seg{i}]' for i in range(len(kept_sections)))
            n = len(kept_sections)

            if n == 1:
                filter_complex_trim = filter_parts[0].replace('[seg0]', '[out]')
                cmd_trim = [
                    'ffmpeg', '-y',
                    '-i', intermediate_path,
                    '-filter_complex', filter_complex_trim,
                    '-map', '[out]',
                    output_path
                ]
            else:
                filter_complex_trim = ';'.join(filter_parts)
                filter_complex_trim += f';{segment_labels}concat=n={n}:v=0:a=1[out]'
                cmd_trim = [
                    'ffmpeg', '-y',
                    '-i', intermediate_path,
                    '-filter_complex', filter_complex_trim,
                    '-map', '[out]',
                    output_path
                ]

            _run_ffmpeg(cmd_trim)

    except FfmpegError as e:
        return jsonify({'error': str(e.message), 'details': e.details}), 500
    except subprocess.TimeoutExpired:
        return jsonify({'error': 'ffmpeg processing timed out (5 min limit).'}), 500
    except Exception as e:
        return jsonify({'error': f'Failed to run ffmpeg: {str(e)}'}), 500
    finally:
        for f in temp_files:
            if os.path.exists(f):
                try:
                    os.remove(f)
                except OSError:
                    pass

    return send_file(
        output_path,
        mimetype='audio/wav',
        as_attachment=True,
        download_name='interview_mix.wav'
    )


class FfmpegError(Exception):
    def __init__(self, message, details=''):
        self.message = message
        self.details = details


def _build_volume_filter(sections, volume_key):
    """Build chained volume filters using enable='between(t,start,end)'."""
    if not sections:
        return "anull"
    filters = []
    for sec in sections:
        start = sec['start']
        end = sec['end']
        vol = sec.get(volume_key, 1.0)
        filters.append(f"volume=enable='between(t,{start:.4f},{end:.4f})':volume={vol:.4f}")
    return ','.join(filters)


def _run_ffmpeg(cmd):
    """Run an ffmpeg command, raising FfmpegError on failure."""
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        raise FfmpegError(
            'ffmpeg processing failed.',
            result.stderr[-2000:] if result.stderr else 'Unknown error'
        )


@app.route('/check-ffmpeg')
def check_ffmpeg_route():
    """Check if ffmpeg is available."""
    available = check_ffmpeg()
    return jsonify({'available': available})


if __name__ == '__main__':
    print("=" * 50)
    print("  Interview Player")
    print("=" * 50)
    if check_ffmpeg():
        print("  ✓ ffmpeg found on PATH")
    else:
        print("  ✗ WARNING: ffmpeg not found on PATH!")
        print("    Export feature will not work.")
    print(f"  Output dir: {OUTPUT_DIR}")
    print("=" * 50)
    app.run(debug=True, port=5000)
