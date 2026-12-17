# Personal Assistant

Ek AI assistant jo aapke devices ko control karta hai. Poora free, poora local —
koi API key nahi, koi monthly bill nahi, internet ke bina bhi chalta hai.

## Kaise kaam karta hai

```
Aap  ──►  Server (Mac)  ──►  Agent (device pe)  ──►  Kaam ho gaya
          ├── Brain: Ollama (local AI)
          └── Hub:   har device ka connection
```

**Server** aapki baat sunta hai, local AI se poochta hai "kya karna hai", phir
sahi device ko command bhejta hai. **Agent** har device pe chalta hai aur wo
command execute karta hai.

Naya device add karna = ek naya agent likhna. Brain ko chhune ki zarurat nahi —
har agent connect hote waqt khud bata deta hai ki wo kya kar sakta hai.

## Setup (ek baar)

```bash
brew install ollama python@3.11
brew services start ollama
ollama pull qwen3:8b
```

## Chalana

Do terminal chahiye.

**Terminal 1 — server:**
```bash
./run.sh server
```
Ye 3 cheezein print karega: pairing code, aur do chat link (ek Mac ke liye, ek phone ke liye).

**Terminal 2 — Mac agent:**
```bash
./run.sh pair <code>    # sirf pehli baar
./run.sh mac
```

Ab server wala link browser mein kholo aur baat karo — wo purple dashboard
khulega, live data ke saath. Halka wala chat page `/lite` pe hai. Ya terminal se:
```bash
./run.sh say "downloads mein kya hai"
```

## Kya bol sakte ho

| Aap bolo | Kya hoga |
|---|---|
| "downloads mein kya hai" | folder ki list |
| "aukra wali file dhoondo" | Spotlight se search |
| "ye link download karo …" | Downloads mein aa jayega |
| "chrome kholo" | app khul jayega |
| "arijit singh chalao" | Apple Music se gaana |
| "volume 30 kar do" | volume set |
| "battery kitni hai" | battery status |
| "youtube pe flutter tutorial search karo" | browser mein search |
| "screen lock kar do" | Mac lock |

## Cloud wale features (OpenAI key ke saath)

Upar wala sab **bina key ke, bina internet ke** chalta hai — wahi is project ka
asli waada hai aur wo nahi badla. Neeche wale aath kaam ek local 8B model se
honge hi nahi: screenshot dekhna, bees step ka plan yaad rakhna, aur code
likhna. In teen cheezon ke liye key lagti hai.

Key nahi hai to ye aath skills catalog mein aati hi nahi — planner unhe dekhta
tak nahi, aur assistant waisa hi rehta hai jaisa pehle tha.

```bash
./run.sh key sk-...        # data/openai.key mein save ho jayegi
./launchd/restart.sh
```

Hatana ho to `./run.sh nokey`.

> `export OPENAI_API_KEY=...` se kaam **nahi** chalega jab server launchd se
> chal raha ho — launchd agent login shell se kuch inherit nahi karta, isliye
> key har process tak pahunchti hai siwaye usi ke jise chahiye. Isliye file.

| Aap bolo | Kya hoga |
|---|---|
| "downloads saaf karo aur badi files ki list do" | **mission** — kai step khud chalayega, har step ka result dekh ke agla decide karega |
| "jira kholo aur mera ticket assign karo" | **screen control** — screenshot dekh ke asli mouse-keyboard se click karega |
| "pata karo X kya hai phir uspe message likho" | **office** — 4 AI workers kaam baant lenge |
| "wo rent agreement kahan hai" | **life search** — aapki files matlab se dhoondega, filename se nahi |
| "aisi skill banao jo …" | **skill forge** — naya Python skill likhega, code dikhayega, turant load karega |
| "meeting ke notes lo" | **scribe** — sunta rahega, phir faisle + action items dega |
| — | **watcher** — har 5 min khud dekhta hai, sirf zaroori baat pe bolta hai |
| — | **missed call** — phone pe call miss hote hi bata dega |

Do cheezein saaf saaf:

- **Screen control** ko System Settings > Privacy & Security > **Accessibility**
  mein permission chahiye. Bina uske click post to ho jaate hain par kuch hota
  nahi — bilkul waisa dikhta hai jaise model galat jagah click kar raha ho.
- **Call uthana AI se nahi hoga.** Android kisi app ko call answer karne nahi
  deta, aur Termux:API mein recording ka koi rasta nahi. Jo ho sakta hai wo ho
  raha hai: miss hote hi pata chal jayega, kisne kiya pata chalega, aur SMS
  jawab bhej sakte ho.

Kharcha kam rakhne ke liye routing abhi bhi local Ollama karta hai. OpenAI
sirf tab chalta hai jab in aath mein se koi kaam ho.

### Model tiers, usage aur budget

Cloud calls model ka naam nahi, **tier** maangte hain — kaunsa model chalega
ye ek jagah (`server/models.py`) tay hota hai:

| Tier | Kaam | Default | Daam ($/10 lakh token, in/out) | Badalna ho to |
|---|---|---|---|---|
| `smart` | planning, mission, code | `gpt-6.2-sol` | 2 / 10 | `ASSISTANT_MODEL_SMART` |
| `fast` | screenshot/screen control, likhna, notes | `gpt-6.1-terra` | 1 / 5 | `ASSISTANT_MODEL_FAST` |
| `small` | timer wale kaam (watcher, drafting) | `gpt-6-luna` | 0.10 / 0.50 | `ASSISTANT_MODEL_SMALL` |

Purane default (gpt-4o family) **14 January 2027 ko band** ho rahe the,
isliye hata diye gaye hain -- naye model saste bhi hain aur behtar bhi.
Screen control jaan-boojh ke `fast` tier pe hai: har step pe screenshot
jaata hai, aur wahi sabse mehenga loop hai; planning aur code `smart`
pe rehte hain jahan gehri soch kaam aati hai.

Purane `ASSISTANT_GPT` / `ASSISTANT_GPT_SMALL` bhi chalte hain. Primary model
baar baar fail ho (429/5xx/network) to ek baar **fallback** model try hota
hai — default mein small tier; `ASSISTANT_MODEL_FALLBACK` se doosra model
chuno ya `none` likh ke band kar do. Galat request (400 jaise) pe fallback
nahi hota, wo doosre model pe bhi utni hi galat hai.

Har call ke tokens `data/usage.json` mein model-wise, din-wise likhe jaate
hain, aur server startup pe aaj ka usage print karta hai.

**Budget brake default mein ON hai: 500,000 tokens/day.** Andaza ye hai:
watcher (har 5 minute, raat ko band) ~125k small tokens/day, ek 20-step
mission ~90k smart tokens, screen control ke 12 step kuch das-hazaar fast
tokens. Matlab aam din -- watcher + do mission + thoda screen kaam --
aaram se andar rehta hai aur kharcha aam taur pe **$1/day se kam** padta
hai; brake sirf us din lagega jab kuch loop mein phans gaya ho. Badalna
ho to:

```bash
export ASSISTANT_DAILY_TOKEN_BUDGET=200000   # aur sakht ceiling
export ASSISTANT_DAILY_TOKEN_BUDGET=0        # brake band (koi ceiling nahi)
```

Ceiling hit hote hi cloud skills Hinglish mein mana kar deti hain aur local
assistant waise hi chalta rehta hai.

## Gmail aur Calendar jodna

OpenAI key ki tarah ye bhi optional hai: Google connected nahi hai to email
aur calendar wali skills catalog mein aati hi nahi, aur assistant waisa hi
rehta hai jaisa pehle tha. Jodne ke baad ye bol sakte ho:

| Aap bolo | Kya hoga |
|---|---|
| "mere email check karo" | inbox ke naye email, bhejnewala + subject |
| "promotions kitne hain" | ginti aur kuch namoone, kuch delete nahi hoga |
| "saare promotions trash kar do" | pehle ginti dikhegi, confirm karne pe Trash mein (30 din tak wapas aa sakte hain) |
| "Priya ko email bhejo ki kal milte hain" | pehle pura email dikha ke confirm maangega |
| "is hafte calendar mein kya hai" | aane wale event |
| "28 December 10 baje assignment ka event banao" | confirm karke event ban jayega |

Email bhejna, trash karna aur event banana -- teeno pehle confirmation
maangte hain. Permanent delete ka koi rasta hi nahi rakha hai; trash hi
hota hai.

### Setup (ek baar, ~10 minute)

OAuth client aapka apna hoga -- is project ka koi shared client nahi hai,
isliye koi secret kahin leak nahi hota aur token sirf aapki machine pe
rehta hai.

1. [Google Cloud Console](https://console.cloud.google.com/) kholo aur
   upar se **naya project** banao (naam kuch bhi, jaise `mera-assistant`).
2. **APIs & Services > Library** mein jaake do API enable karo:
   **Gmail API** aur **Google Calendar API**.
3. **APIs & Services > OAuth consent screen**:
   - User type **External** chuno, app ka naam aur apna email bharo.
   - **Test users** mein apna khud ka Gmail address add karo. (App
     "testing" mode mein rahega, isliye Google consent screen pe
     "unverified app" ki warning dikhayega -- wo aapka apna app hai,
     **Advanced > Go to ... (unsafe)** dabake aage badho.)
   - Ek zaroori baat: testing mode mein refresh token **7 din** mein
     expire ho jata hai, phir `./run.sh google-connect` dobara chalana
     padega. Isse bachna hai to consent screen ko **Publish app** karke
     production mein le jao -- apne personal use ke liye verification
     ki zarurat nahi padti, bas warning wala step rehta hai.
4. **APIs & Services > Credentials > Create credentials > OAuth client
   ID**: application type **Desktop app** chuno, naam do, create karo.
5. Bane hue client ke saamne **download (JSON)** wala button dabao. File
   ko project ke `data/` folder mein is naam se rakho:

   ```
   data/google_client.json
   ```

6. Ab connect karo:

   ```bash
   ./run.sh google-connect
   ```

   Browser mein Google consent khulega. Wahi account chuno jiska email
   chahiye, saari permissions allow karo. "Ho gaya" dikhe to tab band
   karke terminal pe wapas aao.
7. Server restart karo (`./launchd/restart.sh`) aur bolo: "mere email
   check karo".

Check karna ho to `./run.sh google-status`. Band karna ho to
`./run.sh google-disconnect` -- ye Google se permission wapas bhi leta hai
aur token file bhi hata deta hai. Google ki taraf se kabhi bhi
[myaccount.google.com/permissions](https://myaccount.google.com/permissions)
se bhi access band kar sakte ho.

### Permissions (scopes) ka matlab

Sirf teen maangi jaati hain, isse zyada nahi:

- **gmail.modify** -- email padhna/search karna aur Trash mein daalna.
  Isse permanent delete **nahi** ho sakta.
- **gmail.send** -- email bhejna. Alag isliye hai taaki consent screen pe
  saaf dikhe ki bhejna bhi shamil hai.
- **calendar.events** -- event dekhna aur banana. Calendar ki sharing
  settings ya poora calendar delete karna ismein nahi aata.

Token `data/google_token.json` mein rehta hai (chmod 600, git mein nahi
jaata) aur access token apne aap refresh hota rehta hai.

## Security

Ye system aapke device pe kuch bhi chala sakta hai, isliye taale lage hain:

1. **Owner key** — chat endpoint bina key ke 401 deta hai. Key `data/owner.key`
   mein hai aur server startup pe link ke saath print hoti hai.
2. **Device pairing** — har device ek one-time code se join karta hai aur uske
   badle permanent token milta hai. Token hashed store hota hai. Ek waqt pe
   ek hi code zinda rehta hai, aur 5 galat koshish pe pairing 5 minute ke
   liye lock ho jaati hai — 6-digit code brute-force nahi hoga.
3. **Path sandbox** — assistant sirf Desktop, Documents, Downloads, Movies,
   Music, Pictures aur Developer ko chhoo sakta hai. `/etc`, `~/.ssh` waghera
   block hain, `..` se bhi bahar nahi nikal sakta.
4. **Approval** — delete, message/email bhejna, call, calendar event banana
   jaise kaam pehle confirmation maangte hain. Confirmation exact action se
   bandha hota hai (jo dikhaya, wahi chalega), 2 minute mein expire ho
   jaata hai, aur ek hi baar chalta hai. Mission/office/watcher khud se
   dangerous kaam kabhi nahi kar sakte — wo ruk ke aapko batayenge, phir aap
   seedha bolke confirm karenge.
5. **Audit log** — har bada kaam `data/audit.jsonl` mein record hota hai:
   kya maanga gaya, approve/deny/expire hua, chala ya fail hua, device pair
   ya revoke hua. Email/message ka body aur koi token/key kabhi record
   nahi hota. Dekhne ke liye: `./run.sh audit` (ya dashboard se `/audit`).
   90 din se purana record apne aap saaf ho jaata hai.

Delete `rm` ki jagah **Trash** mein jaata hai — galti recover ho sakti hai.

### Secrets kahan rehte hain

Sab kuch `data/` mein hai, jo git mein kabhi nahi jaata. Folder 700, har
secret file 600 — server startup pe check karke loose permission khud theek
kar deta hai (`./run.sh security-check` se haath se bhi dekh sakte ho):

| File | Kya hai | Badalna / hatana ho to |
|---|---|---|
| `data/owner.key` | chat ki chaabi | file delete karke server restart — nayi banegi, purane link band |
| `data/openai.key` | OpenAI API key | `./run.sh key sk-...` se nayi, `./run.sh nokey` se hatao; OpenAI dashboard se bhi revoke kar sakte ho |
| `data/google_client.json` | aapka Google OAuth client | Google Cloud Console se naya download karke replace karo |
| `data/google_token.json` | Google refresh token | `./run.sh google-disconnect` (Google pe bhi revoke hota hai) |
| `data/devices.json` | paired devices (token hashed) | `./run.sh revoke <device-id>` |
| `data/server.key` | TLS private key | `./run.sh nohttps`, phir `./run.sh https` se nayi |
| `data/audit.jsonl` | bada-kaam record | sirf padho; delete karne se history jaayegi, system chalega |

## Android phone jodna

Phone pe (Play Store se nahi — **F-Droid** se):

1. **F-Droid** install karo — fdroid.org
2. F-Droid se **Termux** aur **Termux:API** — dono
3. Termux kholo aur server console pe jo line chhapi hai wo paste karo:

```
curl -s 'http://<mac-ip>:8765/setup.sh?key=<key>' | sh
```

Bas. Wo ek command sab kuch karti hai — python, termux-api, storage permission,
agent files, aur pairing. Uske baad phone pe:

```
cd ~/assistant-agent && python agent.py
```

> Play Store wala Termux purana hai aur `termux-api` usme kaam nahi karta.
> F-Droid se hi lena.

### Phone pe kya bol sakte ho

| Aap bolo | Kya hoga |
|---|---|
| "mummy ko call karo" | call — pehle confirm poochega |
| "papa ko message bhejo ki late aaunga" | SMS — pehle confirm |
| "naye message padho" | inbox sunayega |
| "arijit ka gaana chalao" | phone ki storage se |
| "torch on kar do" | flashlight |
| "phone ki battery kitni hai" | battery + temperature |
| "location batao" | GPS + maps link |
| "ye link download karo …" | Android download manager |

Call aur SMS dono **confirm maangte hain** — kisi galat aadmi ko call ya
message chala jaana wapas nahi ho sakta.

## iPhone jodna

iPhone **device nahi** banega — **controller** banega. Wajah: iOS kisi app ko
background mein hamesha chalne nahi deta, aur call/SMS/app control kisi bhi
third-party app ko allow nahi karta. Ye Apple ka system-level block hai.

Jo ho sakta hai, wo actually zyada kaam ka hai: **Siri se pura system chalana.**

```
"Hey Siri, Assistant"  ->  "Mac pe Chrome kholo"  ->  ho gaya
```

Server chalu karo aur console pe jo link chhapa hai wo **iPhone pe kholo**:

```
https://<mac-ip>:8765/ios?key=<key>
```

Us page pe teen cheezein hain, sab step-by-step:

1. **Chat app home screen pe** — Safari se Add to Home Screen, apna icon mil jayega
2. **Certificate trust** — HTTPS on ho to Shortcuts self-signed cert reject karta
   hai, isliye ek baar install karna padta hai (page pe button hai)
3. **Siri Shortcut** — 5 action ka shortcut; URL aur key page pe copy button ke
   saath diye hain, kuch type nahi karna

Shortcut ke liye server pe alag endpoint hai — `/ask` — jo plain text leta hai
aur plain text deta hai. Shortcuts ko JSON parse karwane se ek extra action
banana padta, aur wahi wo jagah hai jahan aadmi haar ke shortcut banana chhod
deta hai.

### iPhone se kya bol sakte ho

Sab kuch jo Mac ya Android kar sakte hain:

| Bolo | Kahan hoga |
|---|---|
| "Mac pe Chrome kholo" | Mac |
| "Downloads mein kya hai" | Mac |
| "Volume 30 kar do" | Mac |
| "Mummy ko call karo" | Android phone |
| "Phone ki battery kitni hai" | Android phone |

iPhone **khud** pe kuch nahi hoga — na call, na SMS, na app control.

## Do device, ek assistant

Dono connected ho to device ka naam le lo:

```
"mac ki battery kitni hai"      -> Mac
"phone ki battery kitni hai"    -> phone
"battery kitni hai"             -> poochega kis device ki
```

Naam na lo aur dono kar sakte ho, to assistant guess nahi karta — poochta hai.

## Device manage karna

```bash
./run.sh devices              # kaun kaun paired hai, kaun online
./run.sh revoke <device-id>   # phone kho gaya? token turant band
```

Revoke turant lagu hota hai — chalta hua connection bhi kat jaata hai.

## Nayi skill add karna

`agents/mac/skills/` (ya `agents/android/skills/`) mein kisi bhi file mein:

```python
@skill("skill_ka_naam", "AI ke liye ye kya karta hai", {"arg": "arg kya hai"})
def skill_ka_naam(arg="") -> str:
    return "kya hua wo yahan"
```

Agent restart karo — bas. Server aur brain apne aap pick kar lenge.

Kuch data delete karta ho to `dangerous=True` lagao; tab pehle confirmation maangega.

## Structure

```
server/     brain (Ollama), hub (device routing), auth, web UI
            cloud.py — jo bhi OpenAI maangta hai, sab ek jagah
            google.py — Gmail + Calendar, jab tak connect na karo tab tak gayab
            autopilot / computer / office / lifesearch / forge / scribe / watcher
agents/mac/ Mac agent + uski skills (control.py = mouse-keyboard)
            skills/plugins/ — jo skills model ne likhi hain
shared/     wire protocol dono ke beech
data/       device tokens, owner key, life index, meeting notes (git mein nahi)
```

## Awaaz se baat karo

Chat page pe **🎙 button** hai — dabao aur bolo. Browser mein voice
recognition mile (Chrome/Edge/Safari) to bolte hue **live text** dikhega aur
baat khatm hote hi khud bhej dega (Hindi+English mix, `hi-IN`). Na mile to
recording isi Mac pe Whisper se transcribe hoti hai, koi audio bahar nahi
jaata — chup hote hi khud bhej deta hai. Header mein **"awaaz"** on karo to
jawab bol ke bhi sunayega; beech mein rokna ho to mic dabao ya Esc.

**Sabse saaf awaaz ke liye — local neural voice (ek command):**

```bash
./run.sh voice-setup
```

Ye Kokoro-82M ki Hindi awaaz install karta hai (~200 MB ek baar, phir
**poora offline, bilkul muft** — koi API key nahi, koi kharcha nahi).
Server restart karo, jawab ab browser ki robotic awaaz ki jagah saaf,
natural Hindi mein aayega. Header ke awaaz menu mein chaar Hindi awaazein
milengi (2 female, 2 male) + ek English; jo pasand aaye chun lo.
Numbers bhi theek bole jaate hain — "बैटरी 85%" sunega "बैटरी पचासी
प्रतिशत". Model `data/voices/` mein rehta hai (git mein nahi jaata).

Voice-setup na chalao to browser ki awaaz chalti rahegi — uske liye Mac pe
System Settings → Accessibility → Spoken Content → System Voice → Manage
Voices mein **Hindi (Lekha, Enhanced)** download kar lo; iPhone pe
Settings → Accessibility → Spoken Content → Voices → Hindi.

Pehli baar Whisper model download hoga (~500MB). Uske baad har command ~4 second.

Bolne wali awaaz bhi browser ki apni hai -- muft, aur yahi default hai.
Cloud awaaz (`/speak`) **band hai jab tak `ASSISTANT_TTS` set na karo**:
purana default model `tts-1` **6 January 2027 ko band** ho raha hai aur
uska successor `/audio/speech` pe hai hi nahi (wo Realtime API pe hai,
aur mehenga bhi hai -- ~$0.024/minute). Isliye tooti hui cheez default
rakhne ke bajaye cloud awaaz opt-in kar di hai; migration (Realtime API)
aage ka kaam hai. Agar kahin `ASSISTANT_TTS=tts-1` set hai to server
startup pe chetaavni dega, aur model band hone ke baad bhi browser ki
muft awaaz waise hi chalegi -- kuch tootega nahi.

### Phone pe mic chahiye to HTTPS chahiye

Browser mic sirf "secure context" mein deta hai. Mac pe `127.0.0.1` secure
maana jaata hai, par phone jab `192.168.x.x` pe aata hai to nahi — mic maangne
se pehle hi block ho jaata hai.

```bash
./run.sh https        # certificate banao
./launchd/restart.sh  # server restart
```

Phone pe pehli baar warning aayegi — **Advanced > Proceed** dabao, ek hi baar.
Certificate self-signed hai; uska kaam sirf browser ko santusht karna hai.
Asli security device token aur owner key hai, wo dono waise hi lage rehte hain.

Wapas hatana ho to `./run.sh nohttps`. Agents dono taraf khud adjust kar lete
hain — re-pair karne ki zarurat nahi.

## Auto-start

```bash
./launchd/install.sh     # Mac ke saath khud chalu
./launchd/restart.sh     # nayi skill add karne ke baad
./launchd/uninstall.sh   # hatana
```

Server aur agent alag-alag chalte hain, taki agent restart karne pe baaki
devices na tootein. Crash ho to launchd apne aap wapas chalu kar deta hai.

Logs: `tail -f data/logs/*.log`

## Test

```bash
./run.sh test
```

310+ test chalte hain:

| Suite | Kya check karta hai |
|---|---|
| `tests/test_brain.py` (22) | planning, fabrication guard, device routing, JSON parsing |
| `test_integration.py` (13) | asli server + asli agent + asli skills, model stub karke |
| `tests/test_android.py` (35) | saare Android skills, nakli Termux pe |
| `tests/test_cloud.py` (55) | cloud half — generated code ka review, click coordinates, index consistency, bina key ke sab chhupa rehna. Ek bhi OpenAI call nahi jaati. |
| `tests/test_google.py` (35) | OAuth URL, token refresh, Gmail search/trash/send, calendar -- sab nakli Google pe, ek bhi asli call nahi |
| `tests/test_models.py` (36) | model tiers, usage ledger, daily budget brake, fallback aur Retry-After — sab nakli transport pe, ek bhi asli call nahi. |

`test_integration.py` mein iPhone wale surfaces bhi hain — `/ask` ka plain text
jawab, `/ios` page ka har placeholder bhara hua hona, icon, manifest, aur ye ki
bina owner key ke sab 401 dete hain.

## Ek zaroori design note

8B model kabhi-kabhi device ka sawaal apne se jawab de deta tha — "battery 85%"
jabki asli 91% thi. Sirf prompt se ye band nahi hua.

Isliye ab **deterministic guard** hai: agar model koi skill nahi chalata aur
uske jawab mein koi digit hai, to wo jawab reject ho jaata hai. Ek baar wapas
poocha jaata hai, aur dobara bhi jhooth bole to owner tak ek honest
"ye main bina check kiye nahi bata sakta" jaata hai.

Device ka koi bhi fact sirf skill chalne se aata hai. Model use bana nahi
sakta. — `server/brain.py`

## Aage kya

- WhatsApp reply — Android Accessibility Service chahiye, Python se nahi hoga
  (Kotlin app banana padega)
- Zyada skills — jo bhi chahiye, `skills/` mein ek function add karna hai
