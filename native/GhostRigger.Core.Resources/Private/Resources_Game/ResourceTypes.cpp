#include "Resources_Game/ResourceTypes.h"

#include <cstdio>

namespace ghostrigger::core::game::core::game::resource_types {

const char* resource_type_name(int resource_type) noexcept {
    switch (resource_type) {
    case 0x0003:
        return "TGA Texture";
    case 0x0004:
        return "WAV Audio";
    case 0x07D2:
        return "Binary MDL";
    case 0x0BBF:
        return "TPC Texture";
    case 0x07EB:
        return "Creature Template";
    case 0x07E9:
        return "Item Template";
    case 0x07F3:
        return "Sound Template";
    case 0x07FA:
        return "Door Template";
    case 0x07FC:
        return "Placeable Template";
    case 0x07ED:
        return "Dialog";
    case 0x07E1:
        return "2DA Table";
    case 0x07F0:
        return "Trigger";
    case 0x0803:
        return "Merchant";
    case 0x07DE:
        return "Module Info";
    case 0x07DC:
        return "Area";
    case 0x07F6:
        return "Faction";
    case 0x07E0:
        return "Walkmesh";
    case 0x07E2:
        return "Talk Table";
    case 0x0808:
        return "Journal";
    case 0x4E25:
        return "Random Encounter";
    case 0x07F8:
        return "Encounter";
    case 0x080A:
        return "Waypoint";
    case 0x07DA:
        return "Compiled Script";
    case 0x080C:
        return "Sound Set";
    case 0x0BC0:
        return "MDX Vertex Data";
    case 0x07E6:
        return "Texture Info";
    case 0x07E7:
        return "Area Instances";
    case 0x0BB8:
        return "Layout";
    case 0x0BB9:
        return "Visibility";
    default:
        thread_local char buffer[16];
        std::snprintf(buffer, sizeof(buffer), "0x%04X", static_cast<unsigned int>(resource_type) & 0xFFFFu);
        return buffer;
    }
}

const char* resource_type_extension(int resource_type) noexcept {
    switch (resource_type) {
    case 0x0003:
        return ".tga";
    case 0x0004:
        return ".wav";
    case 0x0006:
        return ".plt";
    case 0x0007:
        return ".ini";
    case 0x000A:
        return ".txt";
    case 0x07D2:
        return ".mdl";
    case 0x0BBF:
        return ".tpc";
    case 0x07EB:
        return ".utc";
    case 0x07E9:
        return ".uti";
    case 0x080A:
        return ".utw";
    case 0x07F3:
        return ".uts";
    case 0x07F8:
        return ".ute";
    case 0x07FA:
        return ".utd";
    case 0x07FC:
        return ".utp";
    case 0x07ED:
        return ".dlg";
    case 0x07E1:
        return ".2da";
    case 0x07F0:
        return ".utt";
    case 0x0803:
        return ".utm";
    case 0x07DE:
        return ".ifo";
    case 0x07DC:
        return ".are";
    case 0x07F6:
        return ".fac";
    case 0x07E0:
        return ".wok";
    case 0x07E2:
        return ".tlk";
    case 0x0808:
        return ".jrl";
    case 0x4E25:
        return ".utr";
    case 0x07DA:
        return ".ncs";
    case 0x0810:
        return ".ndb";
    case 0x0811:
        return ".ptm";
    case 0x0812:
        return ".ptt";
    case 0x080C:
        return ".ssf";
    case 0x270D:
        return ".erf";
    case 0x0BC0:
        return ".mdx";
    case 0x07DF:
        return ".bic";
    case 0x07F5:
        return ".gff";
    case 0x0809:
        return ".sav";
    case 0x07E6:
        return ".txi";
    case 0x07E7:
        return ".git";
    case 0x0BB8:
        return ".lyt";
    case 0x0BB9:
        return ".vis";
    default:
        thread_local char buffer[8];
        std::snprintf(buffer, sizeof(buffer), ".%04x", static_cast<unsigned int>(resource_type) & 0xFFFFu);
        return buffer;
    }
}

const char* resource_type_contracts_schema_json() noexcept {
    static constexpr const char* kJson =
        R"({"schema":"game_resource_types_native.v1",)"
        R"("source":"src/core/game/game_library_ext.py",)"
        R"("native_scope":["resource type id to extension lookup","resource type id to display name lookup","unknown type fallback formatting"],)"
        R"("python_fallback":["TLKReader binary parsing","GFFReader binary parsing","2DA library reads","KEY/BIF/ERF resource access","PyKotor loader bridge","stock model import normalisation"],)"
        R"("reason_python_fallback":"binary game-file parsing, archive access, PyKotor integration, and model import mutation need ground-truth validation before semantic native ports"})";
    return kJson;
}

} // namespace ghostrigger::core::game::core::game::resource_types
