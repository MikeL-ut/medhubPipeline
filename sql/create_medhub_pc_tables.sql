-- Run in the destination database using SSMS and the MedHub linked server.
-- Existing destination tables are preserved.
SET XACT_ABORT ON;

IF OBJECT_ID(N'dbo.Medhub_pc_logs', N'U') IS NULL
    SELECT TOP (0) * INTO [dbo].[Medhub_pc_logs]
    FROM [SWMSDWDBPRD11].[MedHubMirror].[rad].[vw_pc_logs];

IF OBJECT_ID(N'dbo.Medhub_pc_logs_procedures', N'U') IS NULL
    SELECT TOP (0) * INTO [dbo].[Medhub_pc_logs_procedures]
    FROM [SWMSDWDBPRD11].[MedHubMirror].[rad].[vw_pc_logs_procedures];

IF OBJECT_ID(N'dbo.Medhub_pc_logs_diagnosis', N'U') IS NULL
    SELECT TOP (0) * INTO [dbo].[Medhub_pc_logs_diagnosis]
    FROM [SWMSDWDBPRD11].[MedHubMirror].[rad].[vw_pc_logs_diagnosis];

IF OBJECT_ID(N'dbo.Medhub_pc_lists_procedures', N'U') IS NULL
    SELECT TOP (0) * INTO [dbo].[Medhub_pc_lists_procedures]
    FROM [SWMSDWDBPRD11].[MedHubMirror].[rad].[vw_pc_lists_procedures];

IF OBJECT_ID(N'dbo.Medhub_pc_lists_locations', N'U') IS NULL
    SELECT TOP (0) * INTO [dbo].[Medhub_pc_lists_locations]
    FROM [SWMSDWDBPRD11].[MedHubMirror].[rad].[vw_pc_lists_locations];

IF OBJECT_ID(N'dbo.Medhub_pc_lists_roles', N'U') IS NULL
    SELECT TOP (0) * INTO [dbo].[Medhub_pc_lists_roles]
    FROM [SWMSDWDBPRD11].[MedHubMirror].[rad].[vw_pc_lists_roles];

IF OBJECT_ID(N'dbo.Medhub_pc_lists_diagnosis', N'U') IS NULL
    SELECT TOP (0) * INTO [dbo].[Medhub_pc_lists_diagnosis]
    FROM [SWMSDWDBPRD11].[MedHubMirror].[rad].[vw_pc_lists_diagnosis];
