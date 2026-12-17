local headings = {[0]={0,-1}, [4]={1,0}, [8]={0,1}, [12]={-1,0}}
local terminals, machines, pipes = {}, {}, {}
local belt_probes = {}
local belts_at_warmup
local issue_list = {}
local fixture

local function key(x, y)
    return x .. ":" .. y
end

local function create(surface, spec, id)
    if not surface.can_place_entity(spec) then
        local nearby = {}
        local x, y = spec.position.x or spec.position[1], spec.position.y or spec.position[2]
        for _, e in pairs(surface.find_entities_filtered{area={{x-0.49,y-0.49},{x+0.49,y+0.49}}}) do
            nearby[#nearby+1] = {name=e.name, position=e.position}
        end
        error("cannot place " .. id .. " (" .. spec.name .. ") at " .. serpent.line(spec.position)
            .. "; nearby entities: " .. serpent.line(nearby))
    end
    return assert(surface.create_entity(spec), "placement failed for " .. id)
end

local function vector(origin, direction, reach)
    local delta = headings[direction]
    return {x=origin.x + delta[1]*reach, y=origin.y + delta[2]*reach}
end

local function same_tile(a, b)
    return math.floor(a.x) == math.floor(b.x) and math.floor(a.y) == math.floor(b.y)
end

local function fluid_storages(entity)
    local boxes = {}
    for i=1,entity.fluids_count do
        local filter = entity.get_fluid_filter(i)
        local box = {index=i, filter=filter and filter.name, fluid=entity.get_fluid(i)}
        if entity.has_fluid_segment(i) then
            box.segment = entity.get_fluid_segment_id(i)
            box.segment_fluid = entity.get_fluid_segment_fluid(i)
        end
        boxes[#boxes+1] = box
    end
    return boxes
end

local function capture_belts()
    local snapshots = {}
    for _, probe in ipairs(belt_probes) do
        local entity = probe.entity
        local lines = {}
        if entity and entity.valid then
            for i=1,entity.get_max_transport_line_index() do
                lines[i] = entity.get_transport_line(i).get_contents()
            end
        end
        snapshots[#snapshots+1] = {tile=probe.tile, entity=probe.id,
            prototype=entity and entity.name, direction=entity and entity.direction,
            lines=lines}
    end
    return snapshots
end

local function connect(a, b)
    local id = defines.wire_connector_id.pole_copper
    local first = assert(a.get_wire_connector(id, true))
    local second = assert(b.get_wire_connector(id, true))
    first.connect_to(second, false, defines.wire_origin.script)
end

script.on_init(function()
    fixture = assert(helpers.json_to_table(payload))
    -- A measurement must survive the entire warm-up independently of the map.
    game.forces.enemy.set_cease_fire(game.forces.player, true)
    local s = game.surfaces[1]
    local b = fixture.bbox
    local area = {{b.min_x-12, b.min_y-12}, {b.max_x+12, b.max_y+12}}
    s.request_to_generate_chunks({(b.min_x+b.max_x)/2, (b.min_y+b.max_y)/2},
        math.ceil(math.max(b.max_x-b.min_x, b.max_y-b.min_y)/64)+2)
    s.force_generate_chunk_requests()
    for _, e in pairs(s.find_entities_filtered{area=area}) do
        if e.type ~= "character" then e.destroy() end
    end
    local tiles = {}
    for x = area[1][1], area[2][1] do
        for y = area[1][2], area[2][2] do
            tiles[#tiles+1] = {name="lab-dark-1", position={x,y}}
        end
    end
    s.set_tiles(tiles)
    local probe_by_tile = {}
    for _, tile in ipairs(fixture.belt_probes or {}) do
        local probe = {tile=tile}
        belt_probes[#belt_probes+1] = probe
        probe_by_tile[key(tile[1],tile[2])] = probe
    end
    local poles, pole_list = {}, {}
    for _, e in ipairs(fixture.entities) do
        if not e.virtual then
            local position = {x=e.x+e.width/2, y=e.y+e.height/2}
            local name = e.name
            local spec = {name=name, position=position, direction=e.direction, force="player"}
            if e.kind == "inserter" then
                spec.direction = e.pickup_direction
            elseif e.kind == "pipe" and e.underground == "input" then
                -- AITorio stores travel direction; Factorio uses surface facing.
                spec.direction = (e.direction+8)%16
            end
            if e.kind == "belt" and e.extra and e.extra.underground then
                spec.name = name:gsub("transport%-belt", "underground-belt")
                spec.type = e.extra.underground
            end
            local native = create(s, spec, e.entity_id)
            if #belt_probes > 0 and (e.kind == "belt" or e.kind == "splitter") then
                for x=e.x,e.x+e.width-1 do
                    for y=e.y,e.y+e.height-1 do
                        local probe = probe_by_tile[key(x,y)]
                        if probe then probe.entity = native; probe.id = e.entity_id end
                    end
                end
            end
            if e.kind == "machine" then
                local recipe = assert(game.forces.player.recipes[e.recipe], "unknown recipe " .. e.recipe)
                recipe.enabled = true
                if native.type ~= "furnace" then
                    native.set_recipe(e.recipe)
                    assert(native.get_recipe() and native.get_recipe().name == e.recipe,
                        "recipe unavailable for " .. e.entity_id)
                end
                machines[#machines+1] = {entity=native, id=e.entity_id, recipe=e.recipe}
            elseif e.kind == "inserter" then
                local pickup = vector(position, e.pickup_direction, e.pickup_distance or 1)
                local drop = vector(position, e.drop_direction, e.drop_distance or 1)
                assert(same_tile(native.pickup_position, pickup) and same_tile(native.drop_position, drop),
                    "native inserter reach/direction mismatch at " .. e.entity_id .. " native "
                    .. serpent.line({native.pickup_position, native.drop_position})
                    .. " expected " .. serpent.line({pickup, drop}))
            elseif e.kind == "splitter" then
                if e.extra.input_priority then
                    native.splitter_input_priority = e.extra.input_priority
                end
                if e.extra.output_priority then
                    native.splitter_output_priority = e.extra.output_priority
                end
            elseif e.kind == "pole" then
                poles[key(e.x,e.y)] = native
                pole_list[#pole_list+1] = native
            end
            if e.kind == "pipe" or e.kind == "pump" then
                pipes[#pipes+1] = {entity=native, id=e.entity_id, expected=e.fluid}
            end
        end
    end
    for _, pole in ipairs(pole_list) do
        pole.get_wire_connector(defines.wire_connector_id.pole_copper, true).disconnect_all()
    end
    for _, wire in ipairs(fixture.wires) do
        connect(assert(poles[key(wire.a[1],wire.a[2])]), assert(poles[key(wire.b[1],wire.b[2])]))
    end
    for _, pole in ipairs(pole_list) do
        local supplied_power = false
        for _, direction in ipairs{0,4,8,12} do
            local pos = vector(pole.position, direction, 2)
            local spec = {name="electric-energy-interface", position=pos, force="player"}
            if s.can_place_entity(spec) then
                local power = create(s, spec, "test electrical supply")
                power.power_production = 1000000000
                power.electric_buffer_size = 1000000000
                power.energy = 1000000000
                supplied_power = true
                break
            end
        end
        if supplied_power then break end
    end
    local counts = {}
    for _, e in ipairs(fixture.entities) do
        if e.kind == "terminal" and e.extra.role == "producer" then
            assert(fixture.supplied[e.item], "undeclared supply " .. e.entity_id)
            counts[e.item] = (counts[e.item] or 0)+1
        end
    end
    for _, e in ipairs(fixture.entities) do
        if e.kind == "terminal" then
            local source = e.extra.role == "producer"
            local fluid = e.extra.kind == "fluid"
            local rate = fixture.products[e.item] or 0
            if fixture.surplus_mode[e.item] == "sink" then rate = rate+(fixture.surplus[e.item] or 0) end
            if source then
                rate = (fixture.outlet_offers or {})[e.entity_id] or fixture.supplied[e.item]/counts[e.item]
            end
            assert(rate > 0, "undeclared drain " .. e.entity_id)
            local name = fluid and "pipe" or e.extra.belt_name or "express-transport-belt"
            local spec = {name=name, position={e.x+0.5,e.y+0.5}, direction=4, force="player"}
            local ref = fixture.net_sources[e.item]
            if source and not fluid and ref and ref.x == e.x and ref.y == e.y then
                spec.direction = ref.direction
            end
            local entity = create(s, spec, e.entity_id)
            local probe = probe_by_tile[key(e.x,e.y)]
            if probe and not fluid then probe.entity = entity; probe.id = e.entity_id end
            terminals[#terminals+1] = {name=e.item, id=e.entity_id, source=source, fluid=fluid,
                logical_terminal=e.extra.logical_terminal,
                entity=entity, rate=rate, offer=source and rate*fixture.supply_multiplier or nil,
                credit=0, measured=0, lane=1}
        end
    end
    if fixture.warmup == 0 and #belt_probes > 0 then belts_at_warmup = capture_belts() end
end)

script.on_event(defines.events.on_tick, function(event)
    local measure = event.tick > fixture.warmup
    if event.tick == fixture.warmup then
        for _, m in ipairs(machines) do m.crafts_at_start = m.entity.products_finished end
        if #belt_probes > 0 then belts_at_warmup = capture_belts() end
    end
    for _, t in ipairs(terminals) do
        assert(t.entity.valid, "test terminal was removed: " .. t.id)
        local count = 0
        if t.source then
            t.credit = math.min(t.credit + t.offer/60, math.max(1, t.offer))
            if t.fluid then
                count = t.entity.insert_fluid{name=t.name, amount=t.credit}
            else
                while t.credit-count >= 1-1e-9 do
                    local stack = {name=t.name, count=1}
                    local lane = t.lane
                    if not t.entity.get_transport_line(lane).insert_at_back(stack) then
                        lane = 3-lane
                        if not t.entity.get_transport_line(lane).insert_at_back(stack) then break end
                    end
                    count = count+1
                    t.lane = 3-lane
                end
            end
            t.credit = t.credit-count
        elseif t.fluid then
            local extraction = fixture.rated_fluid_sinks and t.rate/60 or 1000000
            count = t.entity.extract_fluid{name=t.name, amount=extraction}
        else
            for lane=1,2 do
                local line = t.entity.get_transport_line(lane)
                for _, stack in ipairs(line.get_contents()) do
                    local removed = line.remove_item(stack)
                    if stack.name == t.name then
                        count = count + removed
                    else
                        issue_list[t.id .. " unexpected " .. stack.name] = true
                    end
                end
            end
        end
        if measure then t.measured=t.measured+count end
    end
    if event.tick == fixture.warmup+fixture.measure then
        local end_states, data, pipe_segments = {}, {}, {}
        for _, m in ipairs(machines) do
            local status = m.entity.status
            for label, value in pairs(defines.entity_status) do
                if status == value then status = label; break end
            end
            local index = m.entity.type == "furnace" and defines.inventory.furnace_source
                or defines.inventory.crafter_input
            local input = index and m.entity.get_inventory(index)
            end_states[#end_states+1] = {entity=m.id, recipe=m.recipe, status=status,
                crafts=m.entity.products_finished - (m.crafts_at_start or 0),
                input=input and input.get_contents() or {},
                fluids=m.entity.get_fluid_contents(), fluid_storages=fluid_storages(m.entity)}
        end
        local seconds = fixture.measure/60
        for _, t in ipairs(terminals) do
            data[#data+1] = {terminal=t.id, rate=t.rate, offer=t.offer, logical_terminal=t.logical_terminal,
                measured=t.measured, per_second=t.measured/seconds,
                fluid_storages=t.fluid and fluid_storages(t.entity) or nil}
        end
        for _, p in ipairs(pipes) do
            pipe_segments[#pipe_segments+1] = {entity=p.id, expected=p.expected,
                position=p.entity.position, fluid_storages=fluid_storages(p.entity)}
        end
        helpers.write_file("aitorio-result.json", helpers.table_to_json{base=script.active_mods.base,
            warmup_seconds=fixture.warmup/60, measured_seconds=seconds, terminals=data,
            end_machine_states=end_states, pipe_segments=pipe_segments, issues=issue_list,
            belt_probes=#belt_probes > 0 and {warmup=belts_at_warmup, finish=capture_belts()} or nil})
        script.finish_test(true)
    end
end)
