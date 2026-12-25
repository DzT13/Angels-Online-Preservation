-- Dual-job switches for the Angels Online Preservation server.
-- This file is appended to the compiled update32 SCRIPT/MAIN.L chunk by
-- tools/build_client_ui_patch.py so the client loads these callbacks at boot.

local MQOL_JOB_SWAP_SENTINEL = 65535
local MQOL_JOB_COMBAT = 1
local MQOL_JOB_PROFESSION = 2
local MQOL_JOB_COMBAT_BUTTON = 28970
local MQOL_JOB_PROFESSION_BUTTON = 28971

function CreateJobSwapButtons(parent)
  if parent == nil or parent == 0 then
    return 0
  end

  local combatButton = window.find(parent, MQOL_JOB_COMBAT_BUTTON)
  local professionButton = window.find(parent, MQOL_JOB_PROFESSION_BUTTON)
  if combatButton == 0 or professionButton == 0 then
    return 0
  end

  window.show(combatButton, true)
  window.show(professionButton, true)
  return 1
end

function OnJobSwitchCombat(dwID, dwCmdID, dwParam, pParam)
  game.netcommand2(10, MQOL_JOB_SWAP_SENTINEL, MQOL_JOB_COMBAT)
  return 1
end

function OnJobSwitchProfession(dwID, dwCmdID, dwParam, pParam)
  game.netcommand2(10, MQOL_JOB_SWAP_SENTINEL, MQOL_JOB_PROFESSION)
  return 1
end
