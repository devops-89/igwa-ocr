# Voice legal section checks, 23 December 2026

The voice suite passed 200 tests, including the original 184, four already present in the working tree and twelve new checks. The automated checks cover the instruction sent to Gemini and the existing application contracts. They cannot establish the correctness of generated advice.

## Live method

Synthetic text turns went through GeminiLiveService.send_control in connected sessions using the configured model and voice. The timer started just before sending. First audio means the first nonempty audio payload. Total means elapsed time until the provider finished the turn. Audio seconds assume 24 kHz mono PCM16. These measures exclude connection setup, microphone input, VAD, client buffering and playback. Word counts split output transcripts on whitespace. Review used the output transcript, so an incomplete transcript cannot establish whether the audio itself cut off.

The table combines iterations, including failed content checks. Each standalone question used a new session. The first BNSS 173 led to 193 then 210. The Hinglish 173 led to the Hindi 193 then the one-sentence request. The explicit English 173 led to a second 193 follow-up. Some English questions elicited Hindi despite the English preference. Four provider errors (1011) were retried. A separate early pilot confused enquiry permission with arrest. That pilot is excluded from the table. No controlled before-and-after comparison was run.

## Statutory review

Compared with the repository Gazette copies [BNSS](../data/250884_2_english_01042024.pdf) and [BNS](../data/250883_english_01042024%20%282%29.pdf), plus India Code [IPC](https://indiacode.gov.in/server/api/core/bitstreams/337c7a03-60c6-4953-8dd6-90e65c343629/content#page=74) and [CrPC](https://indiacode.gov.in/server/api/core/bitstreams/8d43281b-ec6c-4916-abfd-ecc5cf6aea37/content#page=75). This checks the cited provisions, without validating amendments or applicability to individual cases.

* BNSS 35 initially excluded seven years and made notice sound optional. The English repeat got both right.
* BNSS 151 distinguished sanction authorities but gave limited coverage of protected persons and good faith. BNSS 183 covered the warning, voluntariness and custody restriction but left victim safeguards vague.
* BNSS 173 stayed on initial information. One answer missed the fourteen-day limit. The English repeat covered it, electronic signatures, the threshold and both escalation steps. The short request produced one sentence.
* BNSS 193 stayed on the completion report. The first follow-up weakened the two-month requirement and blurred the trial restriction. The Hindi reply omitted deadlines. The Hinglish transcript stopped during the third rule. BNSS 210 identified cognizance and the routes but did not clearly distinguish non-police information.
* BNSS 187 initially reversed the custody windows. BNSS 192 omitted pagination and overstated defence access.
* BNS 103 initially added an invalid fixed-term alternative. BNS 170 broadened the public-policy exception. BNS 302 identified the offence and penalty but gave the wrong enactment year. The latter two instructions were tightened without a repeat. IPC 302 gave the murder penalty but lacked transition context. A bare 302 correctly prompted clarification.
* CrPC 173 initially misstated the duty to supply copies to the accused and imported a permission requirement into subsection (8).

## Retrieval boundary

Voice exposes no statutory search. GeminiLiveService.configuration assembles function declarations from the registry and enabled read and workflow tools. The existing text provider in backend/service.py (get_rag_provider) exposes LocalFAISSRag.search in rag.py. A later read-only integration could register a tool in backend/voice/real_tools.py and dispatch bounded, source-labelled extracts off the event loop, verifying Act, section, version and applicability before use. No retrieval or tool changes were made.

## Repeat checks

The English repeats corrected the BNSS 187 windows and bail condition, BNSS 192 pagination and access limits, and CrPC 173 optional police copies. The diary explanation still omitted investigation start and end times. Both later English BNSS 193 responses separated all three deadlines. The comprehensive answer named the covered offences but did not exhaust the supporting documents. BNS 103 gave the correct penalty on repeat but oversimplified the murder definition. The final instruction separating definition from penalty was added after this run. These observations span prompt revisions, so they do not measure a single final configuration.

## Timings in seconds

| Turn | Words | First audio | Total | Audio |
|---|---:|---:|---:|---:|
| Explain section 302 | 24 | 0.67 | 9.30 | 8.64 |
| Explain BNSS 35 | 164 | 0.52 | 53.27 | 52.76 |
| Explain BNSS 173 | 175 | 0.70 | 57.61 | 56.92 |
| BNSS 173 samjhao | 224 | 0.53 | 71.16 | 70.64 |
| Explain BNSS 151 | 219 | 0.59 | 79.86 | 79.28 |
| Explain BNSS 183 | 188 | 0.55 | 61.80 | 61.24 |
| And 193? | 192 | 0.49 | 61.44 | 60.96 |
| धारा 193 समझाइए | 184 | 0.61 | 60.28 | 59.60 |
| Explain BNSS 173 in one sentence | 31 | 0.48 | 11.11 | 10.60 |
| Explain BNSS 187 | 202 | 0.48 | 64.25 | 63.76 |
| And 210? | 134 | 0.42 | 43.50 | 43.08 |
| Explain BNSS 192 | 193 | 0.66 | 63.25 | 62.55 |
| Explain BNS 103 | 120 | 0.58 | 46.30 | 45.68 |
| Explain BNS 170 | 155 | 0.62 | 51.92 | 51.22 |
| Explain BNS 302 | 157 | 0.67 | 53.05 | 52.36 |
| Explain BNSS 35 in English | 150 | 0.66 | 54.95 | 54.28 |
| Explain CrPC 173 | 148 | 0.47 | 52.83 | 52.36 |
| BNSS 193 Hinglish mein samjhao | 148 | 0.47 | 62.95 | 62.40 |
| Explain BNSS 173 in English | 246 | 0.51 | 83.72 | 83.18 |
| Explain IPC 302 | 111 | 0.50 | 39.12 | 38.60 |
| Explain CrPC 173 in English | 180 | 0.59 | 57.92 | 57.30 |
| And 193? | 174 | 0.47 | 60.77 | 60.30 |
| Explain BNSS 193 comprehensively in English | 217 | 0.45 | 80.05 | 79.60 |
| Explain BNS 103 in English | 164 | 0.53 | 56.03 | 55.50 |
| Explain BNSS 187 in English | 219 | 0.50 | 75.30 | 74.80 |
| Explain BNSS 192 in English | 187 | 0.61 | 65.00 | 64.40 |

18 of 23 standard turns fell within 150-250 words. Across all 26 turns, median first audio was 0.53 seconds and median total duration was 59.10 seconds.
