extends RefCounted
## Compare a 20 ms microphone frame with recent Angela speaker samples.
## A local reference helps reject loudspeaker leakage without muting during replies.

const RATE := 2000
const HISTORY := 2000 # One second covers device latency and a slow desktop render frame.
const CUTOFF := 650.0
const MIN_MATCH_POWER := 0.000000001
const SETTLING := 4 # Discard the first 2 ms after initializing the microphone filter.
var _history := PackedFloat32Array()
var _energy_history := PackedFloat32Array()
var _phase := 0
var _sum := 0.0
var _sum_squares := 0.0
var _count := 0
var _low1 := 0.0
var _low2 := 0.0
var _low3 := 0.0
var _history_start := 0
var _next_match := -1
var _prediction_age := 0
var _echo_gain := 0.0
var strong_near_end := false


func clear() -> void:
	_history.clear()
	_energy_history.clear()
	_phase = 0
	_sum = 0.0
	_sum_squares = 0.0
	_count = 0
	_low1 = 0.0
	_low2 = 0.0
	_low3 = 0.0
	_history_start = 0
	_next_match = -1
	_prediction_age = 0
	_echo_gain = 0.0
	strong_near_end = false


func push_reference(samples: PackedVector2Array, rate: int) -> void:
	var alpha := 1.0 - exp(-TAU * CUTOFF / rate)
	for stereo in samples:
		# The microphone and output have different clocks. Without anti-aliasing,
		# sibilants fold to unrelated low frequencies after the two decimators.
		var mono := (stereo.x + stereo.y) * 0.5
		_low1 += alpha * (mono - _low1)
		_low2 += alpha * (_low1 - _low2)
		_low3 += alpha * (_low2 - _low3)
		_sum += _low3
		_sum_squares += mono * mono
		_count += 1
		_phase += RATE
		if _phase >= rate:
			_history.append(_sum / _count)
			_energy_history.append(_sum_squares / _count)
			_sum = 0.0
			_sum_squares = 0.0
			_count = 0
			_phase -= rate
	if _history.size() > HISTORY:
		_history_start += _history.size() - HISTORY
		_history = _history.slice(-HISTORY)
		_energy_history = _energy_history.slice(-HISTORY)


func advance_frame(samples: int) -> void:
	if _next_match >= 0:
		_next_match += samples
		_prediction_age += 1


func _remember(index: int, n: int, mic_energy: float, room_power: float) -> void:
	var energy := 0.0
	for j in n:
		energy += _energy_history[index+j]
	if energy > MIN_MATCH_POWER * n and mic_energy > room_power*n:
		_echo_gain = sqrt((mic_energy - room_power*n) / energy)
	_next_match = _history_start + index + n + SETTLING
	_prediction_age = 0


func _sibilant_match(mic_energy: PackedFloat32Array, index: int, room_power: float) -> bool:
	# High-frequency consonants survive the acoustic path in energy, but their
	# sample phases can change drastically. Compare short broadband envelopes
	# only at the delay and near the gain already fitted to the preceding voice.
	var dot := 0.0
	var mic_power := 0.0
	var ref_power := 0.0
	for j in range(0, mic_energy.size(), 6):
		var ref := 0.0
		var mic := 0.0
		for k in range(j, mini(j+6, mic_energy.size())):
			ref += _energy_history[index+k]
			mic += mic_energy[k]
		mic = maxf(0, mic - room_power * mini(6, mic_energy.size()-j))
		dot += sqrt(ref * mic)
		ref_power += ref
		mic_power += mic
	if ref_power < MIN_MATCH_POWER * mic_energy.size() or ref_power * _echo_gain * _echo_gain < room_power * mic_energy.size() * 0.35:
		return false
	var gain := dot / ref_power
	return (gain > _echo_gain * 0.45 and gain < _echo_gain * 1.65
			and mic_power - dot * gain < 0.075 * mic_power)


func _matches_over_noise(dot: float, power: float, mic: float, full: float, index: int, n: int, room: float, locked: bool) -> bool:
	if room <= 0 or power < MIN_MATCH_POWER * n:
		return false
	var gain := absf(dot) / power
	if gain > 4.0:
		return false
	var coherent := absf(dot) * gain
	if coherent < mic * (0.3 if locked else 0.58) or mic - coherent > 1.3 * room * n:
		return false
	if locked and (gain < 0.5 * _echo_gain or gain > 1.8 * _echo_gain):
		return false
	var ref := 0.0
	for j in n:
		ref += _energy_history[index+j]
	# A matching pitch alone could hide another person. Also require the
	# full-band input to fit the speaker power plus this room's noise floor.
	var from_speaker := gain * gain * ref
	return from_speaker > 0.35 * room * n and absf(full - from_speaker - room*n) < 0.95*room*n


func resembles_playback(pcm: PackedByteArray, room_rms := 0.0) -> bool:
	strong_near_end = false
	var n := pcm.size() / 16 - SETTLING
	if n < 24 or _history.size() < n:
		return false
	var mic := PackedFloat32Array()
	mic.resize(n)
	var mic_energy := PackedFloat32Array()
	mic_energy.resize(n)
	var mic_power := 0.0
	var broadband_power := 0.0
	var alpha := 1.0 - exp(-TAU * CUTOFF / 16000.0)
	var low1 := float(pcm.decode_s16(0)) / 32768.0
	var low2 := low1
	var low3 := low1
	for i in n + SETTLING:
		var total := 0.0
		var energy := 0.0
		for j in 8:
			var value := float(pcm.decode_s16((i * 8 + j) * 2)) / 32768.0
			energy += value * value
			low1 += alpha * (value - low1)
			low2 += alpha * (low1 - low2)
			low3 += alpha * (low2 - low3)
			total += low3
		if i >= SETTLING:
			var value := total / 8.0
			mic[i - SETTLING] = value
			mic_power += value * value
			mic_energy[i - SETTLING] = energy / 8.0
			broadband_power += energy / 8.0
	# A single fitted echo gain removes coherent energy. Strong independent
	# residual counts as near-end speech, even if Angela is still speaking.
	var residual_limit := minf(0.28 * mic_power, maxf(0.00012 * n, 0.11 * mic_power))
	var predicted := _next_match - _history_start
	var room_power := room_rms * room_rms
	if _next_match >= 0:
		advance_frame(n + SETTLING)
		if _prediction_age < 8 and _echo_gain > 0 and predicted >= 5 and predicted + n + 5 < _energy_history.size():
			# Give a loud near-end onset the usual fast interruption when its
			# energy clearly exceeds even the recent echo plus measured noise.
			var possible_echo := 0.0
			for offset in [-5, 0, 5]:
				var ref := 0.0
				for j in n:
					ref += _energy_history[predicted + offset + j]
				possible_echo = maxf(possible_echo, ref * _echo_gain * _echo_gain)
			strong_near_end = broadband_power > 2.6 * (possible_echo + n * room_power)
		if _prediction_age <= 12 and mic_power < 0.035*broadband_power + 0.85*room_power*n:
			for i in range(maxi(0, predicted-4), mini(_history.size()-n+1, predicted+5)):
				if _sibilant_match(mic_energy, i, room_power):
					# Keep advancing on the last waveform lock, rather than drifting
					# towards arbitrary positions within a sustained consonant.
					return true
		# Running device clocks advance together for adjacent microphone frames.
		# Search close to the last match first, keeping the full history for resync.
		for i in range(maxi(0, predicted - 3), mini(_history.size() - n, predicted + 4)):
			var dot := 0.0
			var power := 0.0
			for j in n:
				var value := (_history[i+j] + _history[i+j+1]) * 0.5
				dot += mic[j] * value
				power += value * value
			if (power > n * MIN_MATCH_POWER and mic_power - dot * dot / power < residual_limit
					or _matches_over_noise(dot, power, mic_power, broadband_power, i, n, room_power, true)):
				_remember(i, n, broadband_power, room_power)
				return true
	if mic_power < n * MIN_MATCH_POWER:
		return false
	var power := 0.0
	var mixed_power := 0.0
	var previous_dot := 0.0
	for j in n:
		power += _history[j] * _history[j]
		if j + 1 < _history.size():
			mixed_power += pow(_history[j] + _history[j+1], 2)
	for i in range(_history.size() - n + 1):
		if i > 0:
			power += _history[i+n-1] * _history[i+n-1] - _history[i-1] * _history[i-1]
		var dot := 0.0
		for j in n:
			dot += mic[j] * _history[i+j]
		if (power > MIN_MATCH_POWER * n and mic_power - dot * dot / power < residual_limit
				or (room_power > 0.000001 and _matches_over_noise(dot,power,mic_power,broadband_power,i,n,room_power,false))):
			_remember(i, n, broadband_power, room_power)
			return true
		# The speaker and microphone have independent clocks. Test the
		# half-sample delay too, using the two adjacent correlations.
		if i > 0:
			var mixed_dot := previous_dot + dot
			if mixed_power > 4.0 * MIN_MATCH_POWER * n and mic_power - mixed_dot * mixed_dot / mixed_power < residual_limit:
				_remember(i, n, broadband_power, room_power)
				return true
			if i+n < _history.size():
				mixed_power += pow(_history[i+n-1]+_history[i+n], 2) - pow(_history[i-1]+_history[i], 2)
		previous_dot = dot
	return false
