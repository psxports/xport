const encoder = new TextEncoder();
const MAX_BODY = 70000;
const MAX_ROOMS = 64;
const MAX_MAIL_BYTES = 262144;
const MEMBER_TIMEOUT = 90000;
const ROOM_TIMEOUT = 600000;
const STUN = [{urls: ['stun:stun.cloudflare.com:3478']}];

class RequestError extends Error
{
    constructor(status, code)
    {
        super(code);
        this.status = status;
    }
}

function requireValue(condition, status = 400, code = 'invalid_request')
{
    if (!condition)
    {
        throw new RequestError(status, code);
    }
}

function reply(value, status = 200)
{
    return Response.json(value, {status, headers: {
        'Cache-Control': 'no-store',
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
        'Access-Control-Allow-Headers': 'Content-Type',
        'X-Content-Type-Options': 'nosniff'
    }});
}

function failure(error)
{
    if (error instanceof RequestError)
    {
        return reply({error: error.message}, error.status);
    }
    // don't log bodies, passwords or session descriptions
    console.error('directory failure', error.name);
    return reply({error: 'service_error'}, 500);
}

async function body(request)
{
    requireValue(request.headers.get('Content-Type')?.split(';')[0].trim() === 'application/json', 415, 'json_required');
    const reader = request.body?.getReader();
    requireValue(reader);
    let size = 0;
    const chunks = [];
    try
    {
        for (;;)
        {
            const chunk = await reader.read();
            if (chunk.done)
            {
                break;
            }
            size += chunk.value.length;
            requireValue(size <= MAX_BODY, 413, 'body_too_large');
            chunks.push(chunk.value);
        }
    }
    finally
    {
        await reader.cancel();
    }
    const bytes = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks)
    {
        bytes.set(chunk, offset);
        offset += chunk.length;
    }
    let value;
    try
    {
        value = JSON.parse(new TextDecoder('utf-8', {fatal: true}).decode(bytes));
    }
    catch
    {
        throw new RequestError(400, 'invalid_json');
    }
    requireValue(value && typeof value === 'object' && !Array.isArray(value));
    return value;
}

function text(value, maximum, allowEmpty = false)
{
    requireValue(typeof value === 'string' && value.length <= maximum && (allowEmpty || value.length > 0) && /^[\x20-\x7e]*$/.test(value));
    return value;
}

function token(value)
{
    requireValue(Number.isInteger(value) && value > 0 && value <= 0xffffffff);
    return value;
}

function metadata(value = {})
{
    requireValue(value && typeof value === 'object' && !Array.isArray(value));
    requireValue(encoder.encode(JSON.stringify(value)).length <= 2048);
    const pending = [[value, 0]];
    while (pending.length)
    {
        const [node, depth] = pending.pop();
        requireValue(depth < 32);
        for (const child of Object.values(node))
        {
            if (child && typeof child === 'object')
            {
                pending.push([child, depth + 1]);
            }
        }
    }
    return value;
}

function randomToken()
{
    let value;
    do
    {
        value = crypto.getRandomValues(new Uint32Array(1))[0];
    } while (!value);
    return value;
}

async function passwordHash(password, salt)
{
    const hash = await crypto.subtle.digest('SHA-256', encoder.encode(salt + ':' + password));
    return [...new Uint8Array(hash)].map(value => value.toString(16).padStart(2, '0')).join('');
}

function online(room)
{
    return room.members.filter(member => member.online);
}

function publicRoom(room)
{
    return {id: room.id, name: room.name, protected: !!room.password, max_players: room.maximum,
        players: online(room).length, join_in_progress: room.joinInProgress, playing: room.playing,
        revision: room.revision, metadata: room.metadata};
}

function privateRoom(room)
{
    return {...publicRoom(room), founder: room.founder, host: room.host, epoch: room.epoch,
        members: room.members.map(member => ({token: member.token, online: member.online, connection: member.connection ?? 1})),
        heartbeat_ms: 30000, ice_servers: STUN};
}

async function turnixServers(secret)
{
    secret = secret.trim();
    if (!/^[\x21-\x7e]+$/.test(secret))
        throw new Error('turn_config');
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 4000);
    let response, data;
    try
    {
        response = await fetch('https://turnix.io/api/v1/credentials/ice', {
            method: 'POST', redirect: 'manual', signal: controller.signal,
            headers: {'Authorization': 'Bearer ' + secret, 'Content-Type': 'application/json', 'Accept': 'application/json'},
            body: JSON.stringify({ttl: 3600})
        });
        if (!response.ok)
            throw new Error('turn_http_' + response.status);
        data = await response.json();
    }
    finally
    {
        clearTimeout(timer);
    }
    const relay = data?.iceServers?.find(server => server.username && server.credential);
    if (!relay || ![relay.username, relay.credential].every(s => typeof s === 'string' && s.length < 256 && !s.includes('\0')))
        throw new Error('invalid_credentials');
    // browsers support TLS over TCP, but not turns over UDP
    const urls = relay.urls.filter(url => typeof url === 'string' &&
        /^(turn:[a-z0-9-]+\.turnix\.io:3478\?transport=(udp|tcp)|turns:[a-z0-9-]+\.turnix\.io:443\?transport=tcp)$/.test(url));
    if (!urls.length || urls.length > 3)
        throw new Error('invalid_relay');
    return {ice_servers: [...STUN, {urls, username: relay.username, credential: relay.credential}], turn_status: 'ready'};
}

export class XportDirectory
{
    constructor(ctx, env)
    {
        this.ctx = ctx;
        this.env = env;
        this.now = Date.now;
        this.rates = new Map();
        this.relays = new Map();
    }

    async fetch(request)
    {
        try
        {
            const value = request.method === 'POST' ? await body(request) : {};
            // one object serializes admissions, ownership and mailbox acknowledgments
            const response = await this.ctx.blockConcurrencyWhile(async () =>
            {
                try
                {
                    return await this.dispatch(request, value);
                }
                catch (error)
                {
                    return failure(error);
                }
            });
            // never hold the directory lock across a provider request
            if (!this.env.TURNIX_API_TOKEN || !response.ok || request.method !== 'POST' ||
                /\/(signal|leave)$/.test(new URL(request.url).pathname))
                return response;
            const result = await response.json();
            const room = result.room;
            if (room && room.players > 1)
            {
                const member = room.members.find(item => item.online && item.token === (result.token ?? value.token));
                if (member)
                    Object.assign(room, await this.iceServers(room.id, member));
            }
            return reply(result, response.status);
        }
        catch (error)
        {
            return failure(error);
        }
    }

    iceServers(room, member)
    {
        const key = room + ':' + member.token + ':' + member.connection;
        const now = this.now();
        const cached = this.relays.get(key);
        if (cached && cached.until > now)
            return cached.servers;
        for (const [id, entry] of this.relays)
        {
            if (entry.until <= now)
                this.relays.delete(id);
        }
        if (this.relays.size >= MAX_ROOMS * 8)
            this.relays.delete(this.relays.keys().next().value);
        const entry = {until: now + 3000000};
        entry.servers = turnixServers(this.env.TURNIX_API_TOKEN).catch(error =>
        {
            entry.until = this.now() + 15000;
            // restrict diagnostics to a fixed set of categories and numeric runtime codes
            const runtime = /(?:internal error|network connection lost|fetch failed|invalid header|not allowed|not supported|disconnected|exceeded|blocked|subrequest|[0-9]{4}: )/i.exec(error.message);
            if (runtime)
                console.warn('turn_request', runtime[0].toLowerCase());
            const reason = /^(turn_http_[0-9]{3}|turn_config|invalid_credentials|invalid_relay)$/.test(error.message) ?
                error.message : ['TimeoutError', 'AbortError'].includes(error.name) ? 'turn_timeout' :
                    error.name === 'SyntaxError' ? 'turn_response' : error.name === 'TypeError' ? 'turn_type' : 'turn_unavailable';
            return {ice_servers: STUN, turn_status: reason};
        });
        this.relays.set(key, entry);
        return entry.servers;
    }

    async sweep()
    {
        const now = this.now();
        const entries = await this.ctx.storage.list({prefix: 'room:'});
        const rooms = [];
        for (const [key, room] of entries)
        {
            if (now - room.updated >= ROOM_TIMEOUT)
            {
                await this.ctx.storage.delete(key);
                continue;
            }
            let changed = false;
            for (const member of room.members)
            {
                if (member.online && now - member.seen >= MEMBER_TIMEOUT)
                {
                    member.online = false;
                    member.messages = [];
                    changed = true;
                }
            }
            const active = online(room);
            if (!active.some(member => member.token === room.host))
            {
                const host = active[0]?.token ?? 0;
                if (host !== room.host)
                {
                    room.host = host;
                    room.epoch++;
                    changed = true;
                }
            }
            if (changed)
            {
                room.revision++;
                await this.save(room);
            }
            rooms.push(room);
        }
        if (rooms.length)
        {
            await this.ctx.storage.setAlarm(now + MEMBER_TIMEOUT);
        }
        return rooms;
    }

    async alarm()
    {
        await this.ctx.blockConcurrencyWhile(() => this.sweep());
    }

    async save(room)
    {
        await this.ctx.storage.put('room:' + room.id, room);
    }

    rate(request)
    {
        const now = this.now();
        for (const [ip, entry] of this.rates)
        {
            if (now - entry.time >= 10000)
            {
                this.rates.delete(ip);
            }
        }
        const ip = request.headers.get('CF-Connecting-IP') ?? 'local';
        let entry = this.rates.get(ip);
        if (!entry)
        {
            requireValue(this.rates.size < 4096, 429, 'rate_limited');
            entry = {time: now, count: 0};
            this.rates.set(ip, entry);
        }
        requireValue(++entry.count <= 120, 429, 'rate_limited');
    }

    async dispatch(request, value)
    {
        this.rate(request);
        const path = new URL(request.url).pathname.split('/');
        const rooms = await this.sweep();
        const requestId = value.request_id === undefined ? 0 : token(value.request_id);
        const requestAddress = request.headers.get('CF-Connecting-IP') ?? 'local';
        if (path.length === 4)
        {
            if (request.method === 'GET')
            {
                return reply({rooms: rooms.filter(room => online(room).length).map(publicRoom)});
            }
            requireValue(request.method === 'POST', 405, 'method_not_allowed');
            const existing = requestId && rooms.find(room => room.createRequest === requestId && room.createAddress === requestAddress);
            if (existing)
            {
                const founder = existing.members.find(member => member.token === existing.founder);
                return reply({token: existing.founder, next_send: founder.sent + 1, room: privateRoom(existing)}, 201);
            }
            requireValue(rooms.length < MAX_ROOMS, 503, 'directory_full');
            text(value.name, 48);
            const password = text(value.password ?? '', 64, true);
            requireValue(Number.isInteger(value.max_players) && value.max_players >= 1 && value.max_players <= 8);
            requireValue(typeof value.join_in_progress === 'boolean');
            const salt = crypto.randomUUID();
            const founder = randomToken();
            const now = this.now();
            const room = {id: crypto.randomUUID(), name: value.name, maximum: value.max_players,
                password: password ? await passwordHash(password, salt) : '', salt,
                joinInProgress: value.join_in_progress, playing: false, metadata: metadata(value.metadata),
                founder, host: founder, epoch: 1, revision: 1, updated: now,
                createRequest: requestId, createAddress: requestAddress,
                members: [{token: founder, connection: 1, seen: now, online: true, messages: [], next: 1, sent: 0}]};
            await this.save(room);
            await this.ctx.storage.setAlarm(now + MEMBER_TIMEOUT);
            return reply({token: founder, next_send: 1, room: privateRoom(room)}, 201);
        }
        requireValue(path.length === 6 && request.method === 'POST', 404, 'not_found');
        const room = rooms.find(room => room.id === path[4]);
        requireValue(room, 404, 'room_not_found');
        const action = path[5];
        if (action === 'join')
        {
            const accepted = requestId && room.members.find(member => member.joinRequest === requestId && member.joinAddress === requestAddress);
            if (accepted)
            {
                requireValue(accepted.online, 409, 'admission_expired');
                return reply({token: accepted.token, next_send: accepted.sent + 1, room: privateRoom(room)});
            }
            const password = text(value.password ?? '', 64, true);
            requireValue(!room.password || await passwordHash(password, room.salt) === room.password, 403, 'wrong_password');
            const requested = value.token === undefined ? 0 : token(value.token);
            let member = room.members.find(member => member.token === requested);
            requireValue(!requested || member, 403, 'member_not_found');
            requireValue(!member?.online, 409, 'already_connected');
            requireValue(online(room).length < room.maximum, 409, 'room_full');
            requireValue(member || !room.playing || room.joinInProgress, 409, 'match_in_progress');
            if (!member)
            {
                requireValue(room.members.length < 64, 409, 'identity_limit');
                let id;
                do
                {
                    id = randomToken();
                } while (room.members.some(member => member.token === id));
                member = {token: id, connection: 0, messages: [], next: 1, sent: 0};
                room.members.push(member);
            }
            requireValue((member.connection ?? 1) < 0xffffffff, 409, 'connection_limit');
            member.connection = (member.connection ?? 1) + 1;
            delete member.controlRequest;
            for (const peer of room.members)
            {
                peer.messages = peer.messages.filter(message => message.from !== member.token);
            }
            member.online = true;
            member.joinRequest = requestId;
            member.joinAddress = requestAddress;
            member.seen = this.now();
            member.messages = [];
            if (!room.host)
            {
                room.host = member.token;
                room.epoch++;
            }
            room.revision++;
            room.updated = this.now();
            await this.save(room);
            return reply({token: member.token, next_send: member.sent + 1, room: privateRoom(room)});
        }
        const member = room.members.find(member => member.token === token(value.token));
        requireValue(member, 403, 'member_not_found');
        requireValue((value.connection === undefined ? 1 : token(value.connection)) === (member.connection ?? 1), 409, 'stale_connection');
        if (member && requestId && member.controlRequest === requestId && member.controlAction === action && member.controlAddress === requestAddress)
        {
            return reply(action === 'leave' ? {} : {room: privateRoom(room)});
        }
        requireValue(member?.online, 403, 'member_not_found');
        const owner = room.playing && room.host === member.token;
        if (owner && value.recovery_epoch === room.epoch)
            room.leaseEpoch = room.epoch;
        let changed = owner || this.now() - member.seen >= 20000;
        if (changed)
        {
            member.seen = this.now();
            room.updated = member.seen;
        }
        let result = {};
        if (action === 'poll')
        {
            const ack = value.ack ?? 0;
            requireValue(Number.isSafeInteger(ack) && ack >= 0 && ack < member.next);
            // serialize takeover with the current owner's heartbeat and epoch
            if (room.playing && value.recovery_epoch === room.epoch && member.token !== room.host)
            {
                const host = room.members.find(peer => peer.online && peer.token === room.host);
                if (host && room.leaseEpoch !== room.epoch)
                {
                    room.leaseEpoch = room.epoch;
                    host.seen = this.now();
                    changed = true;
                }
                else if (host && this.now() - host.seen >= 4000)
                {
                    host.online = false;
                    host.messages = [];
                    room.host = member.token;
                    room.epoch++;
                    room.revision++;
                    room.leaseEpoch = room.epoch;
                    member.seen = this.now();
                    changed = true;
                }
            }
            if (member.messages.some(message => message.sequence <= ack))
            {
                member.messages = member.messages.filter(message => message.sequence > ack);
                changed = true;
            }
            result = {room: privateRoom(room), next_send: member.sent + 1, messages: member.messages};
        }
        else if (action === 'signal')
        {
            const destination = room.members.find(other => other.token === token(value.to) && other.online);
            requireValue(destination && destination !== member, 404, 'recipient_not_found');
            requireValue((value.to_connection === undefined ? 1 : token(value.to_connection)) === (destination.connection ?? 1), 409, 'stale_recipient');
            requireValue(value.kind === 'offer' || value.kind === 'answer');
            requireValue(typeof value.data === 'string' && encoder.encode(value.data).length <= 65536 && !value.data.includes('\0'));
            requireValue(Number.isSafeInteger(value.id) && value.id > 0, 400, 'invalid_sequence');
            // retrying the latest accepted send is idempotent
            if (value.id <= member.sent)
            {
                requireValue(value.id === member.sent, 409, 'stale_send');
                return reply({accepted: value.id});
            }
            requireValue(value.id === member.sent + 1, 409, 'send_gap');
            const pendingBytes = room.members.reduce((sum, peer) => sum + peer.messages.reduce((total, message) => total + encoder.encode(message.data).length, 0), 0);
            requireValue(pendingBytes + encoder.encode(value.data).length <= MAX_MAIL_BYTES && destination.messages.length < 64, 429, 'mailbox_full');
            destination.messages.push({sequence: destination.next++, from: member.token, connection: member.connection ?? 1, kind: value.kind, data: value.data});
            member.sent = value.id;
            result = {accepted: value.id};
            changed = true;
        }
        else if (action === 'update')
        {
            requireValue(member.token === room.host, 403, 'host_required');
            requireValue(value.epoch === room.epoch && value.revision === room.revision, 409, 'stale_room');
            const count = value.max_players ?? room.maximum;
            requireValue(Number.isInteger(count) && count >= online(room).length && count <= 8);
            requireValue(value.playing === undefined || typeof value.playing === 'boolean');
            requireValue(value.join_in_progress === undefined || typeof value.join_in_progress === 'boolean');
            const nextMetadata = metadata(value.metadata ?? room.metadata);
            const name = text(value.name ?? room.name, 48);
            const password = value.password === undefined ? undefined : text(value.password, 64, true);
            room.maximum = count;
            room.name = name;
            room.metadata = nextMetadata;
            room.joinInProgress = value.join_in_progress ?? room.joinInProgress;
            room.playing = value.playing ?? room.playing;
            if (password !== undefined)
            {
                room.password = password ? await passwordHash(password, room.salt) : '';
            }
            room.revision++;
            result = {room: privateRoom(room)};
            changed = true;
        }
        else if (action === 'transfer')
        {
            requireValue(member.token === room.host, 403, 'host_required');
            requireValue(value.epoch === room.epoch, 409, 'stale_room');
            const next = room.members.find(other => other.token === token(value.to) && other.online);
            requireValue(next && next !== member, 409, 'invalid_successor');
            room.host = next.token;
            room.epoch++;
            room.revision++;
            result = {room: privateRoom(room)};
            changed = true;
        }
        else if (action === 'leave')
        {
            member.online = false;
            member.messages = [];
            if (member.token === room.host)
            {
                room.host = online(room)[0]?.token ?? 0;
                room.epoch++;
            }
            room.revision++;
            changed = true;
        }
        else
        {
            throw new RequestError(404, 'not_found');
        }
        if (changed)
        {
            if (requestId && ['update', 'transfer', 'leave'].includes(action))
            {
                member.controlRequest = requestId;
                member.controlAction = action;
                member.controlAddress = requestAddress;
            }
            room.updated = this.now();
            await this.save(room);
        }
        return reply(result);
    }
}

export default {
    async fetch(request, env)
    {
        try
        {
            const url = new URL(request.url);
            if (request.method === 'OPTIONS')
            {
                return reply({});
            }
            if (url.pathname === '/health' && request.method === 'GET')
            {
                return reply({service: 'xport-net', version: 1, turn: !!env.TURNIX_API_TOKEN});
            }
            if (url.pathname === '/v1/ice' && request.method === 'GET')
            {
                return reply({ice_servers: STUN, turn: false});
            }
            const match = /^\/v1\/([a-z0-9_-]{1,32})\/rooms(?:\/([a-f0-9-]{36})\/(join|poll|signal|update|transfer|leave))?$/.exec(url.pathname);
            requireValue(match && (env.GAMES ?? '').split(',').includes(match[1]), 404, 'not_found');
            requireValue(request.method === 'GET' || request.method === 'POST', 405, 'method_not_allowed');
            return await env.DIRECTORIES.getByName(match[1]).fetch(request);
        }
        catch (error)
        {
            return failure(error);
        }
    }
};
